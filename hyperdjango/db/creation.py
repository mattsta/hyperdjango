"""Test database creation of the pg.zig backend."""

import contextlib
import sys

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.db.backends.base.creation import BaseDatabaseCreation
from django.db.backends.utils import strip_quotes

from hyperdjango._hyperdjango_native import _db_close_pool
from hyperdjango.db.pgzig_connection import DuplicateDatabase


class DatabaseCreation(BaseDatabaseCreation):
    def _quote_name(self, name):
        return self.connection.ops.quote_name(name)

    def _get_database_create_suffix(self, encoding=None, template=None):
        suffix = ""
        if encoding:
            suffix += f" ENCODING '{encoding}'"
        if template:
            suffix += f" TEMPLATE {self._quote_name(template)}"
        return suffix and "WITH" + suffix

    def sql_table_creation_suffix(self):
        test_settings = self.connection.settings_dict["TEST"]
        if test_settings.get("COLLATION") is not None:
            raise ImproperlyConfigured(
                "PostgreSQL does not support collation setting at database "
                "creation time."
            )
        return self._get_database_create_suffix(
            encoding=test_settings["CHARSET"],
            template=test_settings.get("TEMPLATE"),
        )

    def _database_exists(self, cursor, database_name):
        cursor.execute(
            "SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s",
            [strip_quotes(database_name)],
        )
        return cursor.fetchone() is not None

    def _execute_create_test_db(self, cursor, parameters, keepdb=False):
        try:
            if keepdb and self._database_exists(cursor, parameters["dbname"]):
                # If the database should be kept and it already exists, don't
                # try to create a new one.
                return
            super()._execute_create_test_db(cursor, parameters, keepdb)
        except DatabaseError as e:
            if not isinstance(e.__cause__, DuplicateDatabase):
                # All errors except "database already exists" cancel tests.
                self.log(f"Got an error creating the test database: {e}")
                sys.exit(2)
            elif not keepdb:
                # If the database should be kept, ignore "database already
                # exists".
                raise

    def _clone_test_db(self, suffix, verbosity, keepdb=False):
        # CREATE DATABASE ... WITH TEMPLATE ... requires closing connections
        # to the template database.
        self.connection.close()
        self.connection.close_pool()

        source_database_name = self.connection.settings_dict["NAME"]
        target_database_name = self.get_test_db_clone_settings(suffix)["NAME"]
        test_db_params = {
            "dbname": self._quote_name(target_database_name),
            "suffix": self._get_database_create_suffix(template=source_database_name),
        }
        with self._nodb_cursor() as cursor:
            try:
                self._execute_create_test_db(cursor, test_db_params, keepdb)
            except DatabaseError:
                try:
                    if verbosity >= 1:
                        self.log(
                            "Destroying old test database for alias {}...".format(
                                self._get_database_display_str(
                                    verbosity, target_database_name
                                ),
                            )
                        )
                    cursor.execute("DROP DATABASE {dbname}".format(**test_db_params))
                    self._execute_create_test_db(cursor, test_db_params, keepdb)
                except DatabaseError as e:
                    self.log(f"Got an error cloning the test database: {e}")
                    sys.exit(2)

    def _destroy_test_db(self, test_database_name, verbosity):
        """Close all pg.zig pools before dropping the test database.

        PostgreSQL refuses DROP DATABASE while connections are open. The
        Django-level connection closes its own pool; any other pool still
        holding a connection to the test database (from temporary or test
        connections) is closed by sweeping the handle space. ``_nodb_cursor``
        opens its own pool afterwards.
        """
        self.connection.close()
        for i in range(32):  # MAX_POOLS
            # blind-except: closing a pool handle that was never opened, or is
            # already closed, is the ordinary case here — this loop sweeps the
            # whole handle space precisely because it does not know which are
            # live, and a handle that refuses to close must not stop the sweep
            # that lets DROP DATABASE succeed.
            with contextlib.suppress(Exception):
                _db_close_pool(i)
        return super()._destroy_test_db(test_database_name, verbosity)
