"""Manages the construction and representation of awdur project databases.

Awdur's project representation is built on top of the fossil file format.

.. seealso::

   `src/schema.c <https://fossil-scm.org/home/file?name=src%2Fschema.c>`__
      The code defining the structure of the database

   `Fossil File Format <https://fossil-scm.org/home/doc/trunk/www/fileformat.wiki>`__
      Defines the structure of each of the main db records, manifest, tickets, etc.

   `Fossil is not Relational <https://fossil-scm.org/home/doc/trunk/www/fossil-is-not-relational.md>`__
      Notes on the overall data model.

"""

from __future__ import annotations

import dataclasses
import datetime as dt
import getpass
import hashlib
import logging
import pathlib
import sqlite3
import subprocess
import typing
import uuid
from contextlib import contextmanager

from awdur.project.db import Artifact
from awdur.project.db import Blob
from awdur.project.db import Config
from awdur.project.db import User
from awdur.project.db import get_project_manifest
from awdur.project.manifest import AwdurManifestBuilder
from awdur.project.render import ProjectRenderer

if typing.TYPE_CHECKING:
    from .export import ProjectExporter

UTC = dt.timezone.utc

SCHEMA = pathlib.Path(__file__).parent / "fossil_schema.sql"


@dataclasses.dataclass
class RepoStats:
    """Simple datatype to hold the output of the ``fossil rebuild --stats`` command."""

    artifacts: int = dataclasses.field(default=0)
    """Total count of artifacts in the project."""

    manifests: int = dataclasses.field(default=0)
    """Count of manifest records."""

    clusters: int = dataclasses.field(default=0)
    """Count of cluster records."""

    tags: int = dataclasses.field(default=0)
    """Count of tag records."""

    wikis: int = dataclasses.field(default=0)
    """Count of wiki pages."""

    attachments: int = dataclasses.field(default=0)
    """Count of attachments."""

    events: int = dataclasses.field(default=0)
    """Count of events (I *think* an event is a 'tech note' in this context)."""

    other: int = dataclasses.field(default=0)
    """Count of 'other' records (e.g. file blobs)."""


class RepoManager:
    """Manages awdur repositories."""

    def __init__(
        self,
        *,
        data_dir: pathlib.Path | None = None,
        clear_cache: bool = False,
        logger: logging.Logger | None = None,
        username: str | None = None,
    ):
        self.logger: logging.Logger = logger or logging.getLogger(__name__)
        """The logger instance to use."""

        self.manifest: AwdurManifestBuilder | None = None
        """If set, signals that the project has started an update transaction."""

        self.dbpath: pathlib.Path = (
            data_dir or pathlib.Path(".").resolve()
        ) / "awdur.fossil"
        """The path to the awdur database."""

        self.stats: RepoStats = RepoStats()
        """Statistics about the repository."""

        self.user: User = self._init_db(username or getpass.getuser(), clear_cache)
        """The user account to use."""

    def __getstate__(self) -> object:
        # So that Sphinx can pickle and unpickle this class, we need to mask any fields
        # that are unpickleable.
        state = self.__dict__.copy()

        # Pickling the manifest builder does not make sense, so we should be safe to
        # just ignore it.
        state["manifest"] = None
        return state

    def _init_db(self, username: str, clear_cache: bool) -> User:
        """Initialize the db if needed and return the user's account record."""

        if (existing_db := self.dbpath.exists()) and clear_cache:
            self.logger.debug("Deleting existing database")
            self.dbpath.unlink()
            existing_db = False

        with self.dbcon() as db:
            if existing_db:
                self.logger.debug("Using existing database")
                # TODO: Validate db structure.
            else:
                self.logger.debug("Configuring blank database")
                _ = db.executescript(SCHEMA.read_text())
                self.logger.debug("Applied schema")

                for conf in [
                    Config("aux-schema", "2015-01-24"),
                    Config("content-schema", "2"),
                    Config("hash-policy", "2"),
                    Config("project-code", gen_project_code()),
                    Config("server-code", value=gen_server_code()),
                ]:
                    self.logger.debug("set: %r", conf)
                    _ = conf.insert(db)

                db.commit()

            if (user := User.find(db, login=username)) is None:
                user = User(
                    username,
                    cap="s",
                    info=username,
                    mtime=dt.datetime.now(tz=UTC),
                ).insert(db)
                db.commit()
            self.logger.debug("user: %r", user.login)

        return user

    @contextmanager
    def dbcon(self):
        """A context manager for connecting to the database."""
        self.logger.debug("Connecting to %r", self.dbpath.as_uri())
        db = sqlite3.connect(self.dbpath)

        yield db

        self.logger.debug("Closing connection to %r", self.dbpath.as_uri())
        db.close()

    def start_update(
        self, comment: str, date: dt.datetime | None = None
    ) -> AwdurManifestBuilder:
        """Start a new project update."""

        if self.manifest is not None:
            self.abort_update()
            raise RuntimeError(
                "Unable to start project update, update already in progress"
            )

        now = date or dt.datetime.now(tz=UTC)

        if (previous_manifest := self.get_awdur_manifest()) is None:
            # Create the root manifest
            self.manifest = pending_manifest = AwdurManifestBuilder.new(
                self.dbpath.as_uri(),
                comment=comment,
                date=now,
                user=self.user,
                logger=self.logger,
            )
            _ = pending_manifest.add_tag("branch", "trunk", propagate=True)
            _ = pending_manifest.add_tag("sym-trunk", propagate=True)
            _ = pending_manifest.add_tag("source", "awdur", propagate=True)

        else:
            self.manifest = pending_manifest = AwdurManifestBuilder.update(
                self.dbpath.as_uri(),
                previous_manifest,
                comment=comment,
                date=now,
                user=self.user,
                logger=self.logger,
            )

        return pending_manifest

    def abort_update(self):
        """Abort the update."""
        if self.manifest is not None:
            self.manifest.abort()
            self.manifest = None

        self.rebuild_metadata()

    def commit_update(self) -> Blob | None:
        """Commit changes to the db.

        This method finalises the manifest, inserts it to the database and commits the
        transaction.

        Returns
        -------
        Blob | None
           The blob containing the committed manifest, if successful
        """

        if (self.manifest) is None:
            raise RuntimeError("Cannot commit update, no update in progress")

        blob = self.manifest.finish()
        self.rebuild_metadata()
        self.manifest = None

        return blob

    def rebuild_metadata(self):
        """Call out to fossil to rebuild the metadata tables."""

        # The majority of the fossil db can be derived from the sequence of artifacts.
        # Rather than attempt to keep up with implementation details of the tool, just
        # run the command provided for this purpose
        result = subprocess.run(
            ["fossil", "rebuild", "--stats", str(self.dbpath)], capture_output=True
        )
        if result.returncode != 0:
            self.logger.error(result.stderr.decode("utf8").strip())
            raise RuntimeError("Unable to rebuild metadata")
        else:
            for line in result.stdout.decode("utf8").splitlines():
                if ":" not in line:
                    continue
                field, value = line.split(":")
                field = field.strip().lower()

                if hasattr(self.stats, field):
                    try:
                        count = int(value.strip())
                    except Exception:
                        count = 0
                        self.logger.error("Unable to parse value: %r", value)

                    setattr(self.stats, field, count)

            self.logger.debug("Rebuilt repository metadata: %r", self.stats)

    def get_awdur_manifest(self, revision: str | None = None) -> Artifact | None:
        """Get the manifest representing awdur's internal state at the given revision.

        Parameters
        ----------
        revision
           Not currently implemented, this function always returns the latest version.

        Returns
        -------
        AwdurManifest | None
           The awdur manifest at the requested revision, or None if not found.
        """
        with self.dbcon() as db:
            cursor = db.execute(
                "SELECT rid FROM awdur_manifests ORDER BY rid DESC LIMIT 1",
            )
            if (row := cursor.fetchone()) is None:
                return None

            rid = row[0]
            if (blob := Artifact.find(db, rid=rid)) is None:
                raise RuntimeError(
                    f"Unable to get awdur manifest, blob rid={rid} not found"
                )

            return blob

    def export(self, project: str, exporter: ProjectExporter, output: pathlib.Path):
        """Export the given project using the given exporter."""

        if self.manifest is not None:
            raise RuntimeError("Cannot export a project while updating.")

        if (blob := self.get_awdur_manifest()) is None:
            raise RuntimeError("Unable to export project, no projects defined")

        self.render_project(project, blob)
        exporter.export(project, self, output)

    def get_project_names(self) -> list[str]:
        """Return the list of defined project names."""

        with self.dbcon() as db:
            cursor = db.execute(
                "SELECT value FROM awdur_properties WHERE tagname='projects' "
                "ORDER BY rid DESC LIMIT 1",
            )
            if (row := cursor.fetchone()) is not None and (value := row[0]) is not None:
                return value.split(",")
            return []

    def get_project_version(
        self, project: str, revision: str | None = None
    ) -> Artifact | None:
        """Get the manifest representing the given project at the given revision.

        Parameters
        ----------
        project
           The name of the project

        revision
           The project's revision.
           If ``None``, return the latest revision.
        """
        with self.dbcon() as db:
            return get_project_manifest(db, project, revision)

    def render_project(self, project: str, blob: Artifact | Blob):
        """Render the named project as defined by the given manifest blob."""
        renderer = ProjectRenderer(self.dbpath, self.user, blob, self.logger)
        renderer.render(project)
        self.rebuild_metadata()


def gen_code_from_uuid():
    # Use uuid4 to get a random data, hash it to get a value compatible with fossil's
    return hashlib.sha1(str(uuid.uuid4()).encode()).hexdigest()


gen_project_code = gen_code_from_uuid
gen_server_code = gen_code_from_uuid
