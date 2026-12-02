"""Tests that the pg.zig database backend loads correctly in Django."""


class TestBackendImport:
    """Test that the backend module structure is correct for Django."""

    def test_import_base(self):
        from hyperdjango.db.base import DatabaseWrapper

        assert DatabaseWrapper.vendor == "postgresql"
        assert DatabaseWrapper.display_name == "PostgreSQL"

    def test_import_features(self):
        from hyperdjango.db.features import DatabaseFeatures

        assert DatabaseFeatures is not None

    def test_import_operations(self):
        from hyperdjango.db.operations import DatabaseOperations

        assert DatabaseOperations is not None

    def test_import_introspection(self):
        from hyperdjango.db.introspection import DatabaseIntrospection

        assert DatabaseIntrospection is not None

    def test_import_schema(self):
        from hyperdjango.db.schema import DatabaseSchemaEditor

        assert DatabaseSchemaEditor is not None

    def test_import_creation(self):
        from hyperdjango.db.creation import DatabaseCreation

        assert DatabaseCreation is not None

    def test_import_client(self):
        from hyperdjango.db.client import DatabaseClient

        assert DatabaseClient is not None

    def test_pg_data_types(self):
        """The backend maps every Django field class to its PostgreSQL type."""
        from hyperdjango.db.base import DatabaseWrapper

        assert "AutoField" in DatabaseWrapper.data_types
        assert "CharField" in DatabaseWrapper.data_types
        assert "DateTimeField" in DatabaseWrapper.data_types
        assert "JSONField" in DatabaseWrapper.data_types
        assert "UUIDField" in DatabaseWrapper.data_types

    def test_pg_operators(self):
        """The backend carries PostgreSQL's lookup operators."""
        from hyperdjango.db.base import DatabaseWrapper

        assert "exact" in DatabaseWrapper.operators
        assert "contains" in DatabaseWrapper.operators
        assert "icontains" in DatabaseWrapper.operators
        assert "regex" in DatabaseWrapper.operators

    def test_connection_class(self):
        from hyperdjango.db.pgzig_connection import PgZigConnection

        conn = PgZigConnection(host="localhost", dbname="test")
        assert conn.host == "localhost"
        assert conn.dbname == "test"
        assert conn.autocommit is False

    def test_built_on_django_base_classes(self):
        """Every component derives from Django's base backend classes and none
        from another backend's, so the backend imports no other driver."""
        from django.db.backends.base.base import BaseDatabaseWrapper
        from django.db.backends.base.client import BaseDatabaseClient
        from django.db.backends.base.creation import BaseDatabaseCreation
        from django.db.backends.base.features import BaseDatabaseFeatures
        from django.db.backends.base.introspection import BaseDatabaseIntrospection
        from django.db.backends.base.operations import BaseDatabaseOperations
        from django.db.backends.base.schema import BaseDatabaseSchemaEditor

        from hyperdjango.db import dbapi
        from hyperdjango.db.base import DatabaseWrapper

        pairs = (
            (DatabaseWrapper, BaseDatabaseWrapper),
            (DatabaseWrapper.client_class, BaseDatabaseClient),
            (DatabaseWrapper.creation_class, BaseDatabaseCreation),
            (DatabaseWrapper.features_class, BaseDatabaseFeatures),
            (DatabaseWrapper.introspection_class, BaseDatabaseIntrospection),
            (DatabaseWrapper.ops_class, BaseDatabaseOperations),
            (DatabaseWrapper.SchemaEditorClass, BaseDatabaseSchemaEditor),
        )
        for cls, base in pairs:
            assert issubclass(cls, base), cls
            foreign = [
                k.__module__
                for k in cls.__mro__
                if k.__module__.startswith("django.db.backends.")
                and not k.__module__.startswith("django.db.backends.base.")
            ]
            assert not foreign, (cls, foreign)
        assert DatabaseWrapper.Database is dbapi

    def test_cursor_interface(self):
        from hyperdjango.db.pgzig_connection import PgZigConnection, PgZigCursor

        cursor = PgZigCursor(PgZigConnection(host="localhost", dbname="test"))
        assert hasattr(cursor, "execute")
        assert hasattr(cursor, "fetchone")
        assert hasattr(cursor, "fetchmany")
        assert hasattr(cursor, "fetchall")
        assert hasattr(cursor, "close")
        assert hasattr(cursor, "description")
        assert hasattr(cursor, "rowcount")
