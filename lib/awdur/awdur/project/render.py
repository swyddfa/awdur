from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import fnmatch
import itertools
import logging
import operator
import pathlib
import re
import sqlite3
import textwrap
import typing
from contextlib import contextmanager

import jinja2

from awdur.project.db import Artifact
from awdur.project.db import Blob
from awdur.project.db import Manifest
from awdur.project.db import get_project_manifest
from awdur.project.manifest import FileProperties
from awdur.project.manifest import FileRevision
from awdur.project.manifest import ManifestBuilder
from awdur.project.manifest import Project
from awdur.project.manifest import load_projects_from_manifest

if typing.TYPE_CHECKING:
    from typing import TypeVar

    T = TypeVar("T")

UTC = dt.timezone.utc


class ProjectRenderer:
    """Responsible for rendering project definitions into a series of manifests in a
    fossil db."""

    def __init__(
        self,
        dbpath: pathlib.Path,
        user: str,
        source: Artifact | Blob,
        logger: logging.Logger | None = None,
    ):
        self.dbpath = dbpath
        """The database to render into."""

        self.user: str = user
        """The username to use."""

        self.source_blob = source
        """The blob containing the source manifest that we are rendering"""

        self.source_manifest = Manifest.fromblob(self.source_blob)
        """The source manifest we are rendering."""

        self.logger = logger or logging.getLogger(__name__)
        """The logger instance to use."""

    @contextmanager
    def dbcon(self):
        """A context manager for connecting to the database."""
        self.logger.debug("Connecting to %r", self.dbpath.as_uri())
        db = sqlite3.connect(self.dbpath)

        yield db

        self.logger.debug("Closing connection to %r", self.dbpath.as_uri())
        db.close()

    def render(self, project_name: str):
        """Render the named project."""

        with self.dbcon() as db:
            projects = load_projects_from_manifest(self.source_manifest, db)
            if (prj := projects.get(project_name)) is None:
                raise RuntimeError(f"Undefined project: {project_name!r}")

            project = self.resolve_project(projects, prj, db)

        previous_manifest: Artifact | Blob | None = None
        env = jinja2.Environment(
            loader=ProjectTemplateLoader(project.templates),
        )

        # The project timeline only tracks changes between revisions, so we need to
        # maintain a record of files seen so that the changes accumulate.
        #
        # TODO: How to delete files?
        timeline = project.timeline
        project_files: dict[str, FileContext] = {}
        for rev, files in sorted(timeline.items(), key=folgzettel_sort):
            self.logger.debug("Exporting revision: %r", rev)
            comment = f"Export project: {project_name}@r{rev}"
            date = dt.datetime.now(tz=UTC)

            if previous_manifest is None:
                # first check in
                builder = ManifestBuilder.new(
                    dbpath=self.dbpath.as_uri(),
                    comment=comment,
                    date=date,
                    user=self.user,
                    logger=self.logger,
                )
                builder.add_tag("branch", project_name, propagate=True)
                builder.add_tag(f"sym-{project_name}", propagate=True)

            else:
                builder = ManifestBuilder.update(
                    dbpath=self.dbpath.as_uri(),
                    previous=previous_manifest,
                    comment=comment,
                    date=date,
                    user=self.user,
                    logger=self.logger,
                )

            builder.add_tag("source", self.source_blob.uuid)
            builder.add_tag("rev", str(rev))

            # Render each file in this revision
            for filename, filerev in files.items():
                if (file := project_files.get(filename)) is None:
                    project_files[filename] = file = filerev
                else:
                    file.update_to(filerev)

                template = env.get_template(file.template)

                context = {"project": project, "file": file}
                insert_fn = make_code_inserter(context)
                # TODO: Can we create an index back to the src?
                content = template.render(**context, insert=insert_fn)
                _ = builder.add_file(
                    filename, content, permissions="x" if file.executable else "w"
                )

            # Check to see if there is an existing manifest at this revision.
            if (
                pblob := get_project_manifest(builder.db, project_name, rev)
            ) is not None:
                existing_manifest = Manifest.fromblob(pblob)

                # Only commit the manifest if the repo checksums are different
                if existing_manifest.rchecksum != builder.calc_rchecksum():
                    previous_manifest = builder.finish()
                else:
                    # Be sure to discard the in-progress manifest to release the db connection.
                    builder.abort()
                    previous_manifest = pblob
            else:
                # Commit the revision
                previous_manifest = builder.finish()

    def resolve_project(
        self, all_projects: dict[str, Project], project: Project, db: sqlite3.Connection
    ):
        """Resolve uuids and orient that project representation in a way that
        facilitates rendering."""

        property_hierarchy = [project.properties]
        props = project.properties

        while props.base is not None:
            base_project = all_projects[props.base]
            property_hierarchy.append(base_project.properties)
            # TODO: Break cycles!
            props = base_project.properties

        filetypes = {}
        profiles = {}
        templates = {}

        for props in reversed(property_hierarchy):
            filetypes.update(props.filetypes)
            profiles.update(props.profile)
            templates.update(props.templates)

        ctx = ProjectContext(
            filetypes=filetypes, profiles=profiles, timeline={}, templates=templates
        )

        for filepath, filespec in project.files.items():
            for rev, filerev in filespec.revisions.items():
                prjrev = ctx.timeline.setdefault(rev, {})
                prjrev[filepath] = self.resolve_file(ctx, filepath, filerev, db)

        return ctx

    def resolve_file(
        self,
        project: ProjectContext,
        filepath: str,
        filerev: FileRevision,
        db: sqlite3.Connection,
    ) -> FileContext:
        """Resolve a file revision, returning the context that should be passed to the
        templates."""

        # Build a list of profiles that apply to this file.
        profiles = [filerev.properties] + [
            project.profiles[profile]
            for pattern, profile in project.filetypes.items()
            if fnmatch.fnmatch(filepath, pattern)
            # TODO: sort by specificity
        ]

        # TODO: Look up base profiles.

        # Apply settings
        executable: str | bool | None = None
        license: str | None = None
        template: str | None = None

        for profile in profiles:
            if executable is None:
                executable = profile.executable
            if license is None:
                license = profile.license
            if template is None:
                template = profile.template

        slots: dict[str, list[FragmentContext]] = collections.defaultdict(list)
        for uuid, fragment in filerev.fragments.items():
            slot = slots[fragment.slot]

            if (blob := Artifact.find(db, uuid=uuid)) is None:
                raise RuntimeError(
                    f"Unable to locate content for fragment: {fragment!r}"
                )

            slot.append(
                FragmentContext(
                    order=fragment.order, uuid=uuid, src=fragment.src, content=blob.text
                )
            )

        return FileContext(
            path=pathlib.Path(filepath),
            executable=executable or False,
            slots=slots,
            licence=license,
            template=template or "default",
        )


@dataclasses.dataclass
class ProjectContext:
    """The context used when rendering a project."""

    filetypes: dict[str, str]
    """The default mapping from filenames to profiles."""

    profiles: dict[str, FileProperties]
    """The project-level defaults for file properties."""

    timeline: dict[str, dict[str, FileContext]]
    """A mapping from revisions to trees of files at the corresponding revision."""

    templates: dict[str, str]
    """The template definitions"""


@dataclasses.dataclass
class FileContext:
    """The context used when rendering a file."""

    path: pathlib.Path
    """The destination filepath."""

    executable: bool | str
    """Indicates if the exported file should be executable."""

    slots: dict[str, list[...]]
    """The named content slots defined on the file."""

    licence: str | None
    """The file's license."""

    template: str
    """The template to use to render the file."""

    def update_to(self, nextrev: FileContext):
        """Update the current context to the next revision."""
        if self.path != nextrev.path:
            # Renames not natively supported, to rename a file 'just' send the content
            # to a new filename.
            raise RuntimeError("Filepaths cannot change between revisions.")

        self.executable = nextrev.executable
        self.license = nextrev.licence
        self.template = nextrev.template
        self.slots.update(nextrev.slots)


@dataclasses.dataclass
class FragmentContext:
    """The context used to represent a code fragment."""

    order: int
    """Number used to sort fragments within a slot into the correct order."""

    uuid: str
    """The uuid of the fragment's blob"""

    src: str
    """The source of the fragment"""

    content: str
    """The actual text."""


class ProjectTemplateLoader(jinja2.BaseLoader):
    """Used to load the templates defined by awdur projects."""

    def __init__(self, templates: dict[str, str]):
        self._templates: dict[str, str] = templates

    def get_source(
        self, environment: jinja2.Environment, template: str
    ) -> tuple[str, None, None]:
        if template in self._templates:
            return (self._templates[template], None, None)

        raise jinja2.TemplateNotFound(template)


def folgzettel_sort(item: str | tuple[str, ...]) -> tuple[int | str, ...]:
    """A key function for use with Python's sorted() function to return a series of
    'folgzettel' numbers in the correct order."""

    if isinstance(item, tuple):
        value = item[0]
    else:
        value = item

    fns = [int, str]
    prefix, *rest = re.split(r"(\d+)", value)
    if prefix != "":
        fns = reversed(fns)
        rest = [prefix, *rest]

    converters = itertools.cycle(fns)
    return tuple(convert(value) for convert, value in zip(converters, rest))


def make_code_inserter(context):
    """Return the implementation of the 'insert' function to use."""

    def insert(
        fragments: list[FragmentContext],
        *,
        indent: int | str | None = None,
        indentchar: str = " ",
        sep: str = "\n\n",
    ) -> str:
        """Insert code into the file."""
        # TODO: Record where these are coming from?
        chunks = (
            f.content for f in sorted(fragments, key=operator.attrgetter("order"))
        )
        code = sep.join(chunks)

        # Treat the code as a template so we can expand nested substitutions
        # - is this a horrible idea??
        t = jinja2.Template(code)
        code = t.render(**context, insert=insert)

        # Handle indentation
        if isinstance(indent, int):
            indent = indent * indentchar

        if indent:
            code = textwrap.indent(code, indent)

        return code

    return insert
