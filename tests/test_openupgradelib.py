import json
import os
import unittest
from io import StringIO
from unittest import mock

import psycopg2

import odoo

# needs to be imported after Odoo initialized, done in test setup
openupgradelib = None
openupgrade = None


class TestOpenupgradelib(unittest.TestCase):
    """
    Test openupgradelib
    """

    def setUp(self):
        global openupgrade, openupgradelib
        super().setUp()

        # < v19
        registry = getattr(odoo, "registry", None)
        if not registry:
            # >= v19
            __import__("odoo", fromlist=["orm"])
            orm = __import__("odoo.orm", fromlist=["registry"])
            registry = orm.registry.Registry

        self.registry = registry(os.environ.get("PGDATABASE"))
        self.cr = self.registry.cursor()
        self.env = odoo.api.Environment(self.cr, odoo.SUPERUSER_ID, {})
        openupgradelib = __import__(
            "openupgradelib", fromlist=["openupgrade", "openupgrade_merge_records"]
        )
        openupgrade = openupgradelib.openupgrade

    def test_migrate_env(self):
        @openupgrade.migrate(use_env=False)
        def migrate_with_cr(cr, version):
            self.assertTrue(isinstance(cr, odoo.sql_db.Cursor))

        @openupgrade.migrate(use_env=True)
        def migrate_with_env(env, version):
            self.assertTrue(isinstance(env, odoo.api.Environment))

        migrate_with_cr(self.cr, "irrelevant.version")
        migrate_with_env(self.cr, "irrelevant.version")

    def test_delete_translations(self):
        record = self.env.ref("base.module_base")

        self.assertNotEqual(
            record.with_context(lang="en_US").description,
            record.with_context(lang="fr_FR").description,
        )

        openupgrade.delete_record_translations(self.cr, "base", ["module_base"])

        invalidate_func = getattr(
            record,
            "invalidate_recordset",
            getattr(record, "invalidate_cache", lambda *args: None),
        )
        invalidate_func()

        self.assertEqual(
            record.with_context(lang="en_US").description,
            record.with_context(lang="fr_FR").description,
        )

    def test_chunked(self):
        records = self.env["ir.module.module"].search([])

        chunked_records = self.env["ir.module.module"]
        for chunk in openupgrade.chunked(records):
            chunked_records += chunk
        self.assertEqual(records, chunked_records)

        chunked_records = self.env["ir.module.module"]
        for chunk in openupgrade.chunked(records, single=True):
            chunked_records += chunk
        self.assertEqual(records, chunked_records)

    def test_rename_field_references(self):
        test_filter = self.env["ir.filters"].create(
            {
                "name": "test filter",
                "model_id": "ir.module.module",
                "domain": "[('name', '=', 'test')]",
                "context": (
                    "{'group_by': ['start_date:year', "
                    "'start_date:month', 'name'], "
                    "'graph_groupbys': ['start_date:week']}"
                ),
            }
        )
        test_filter_2 = self.env["ir.filters"].create(
            {
                "name": "test filter 2",
                "model_id": "ir.module.module",
                "context": (
                    '{"group_by": ["start_date:quarter", "start_date_2"], '
                    "'pivot_row_groupby': ['start_date:iso_week_number'], "
                    "'graph_measure':'name'}"
                ),
            }
        )
        openupgrade.rename_field_references(
            self.env,
            [
                ("ir.module.module", "name", "renamed_name"),
                ("ir.module.module", "start_date", "date_start"),
            ],
        )
        openupgrade.openupgrade_tools.invalidate_cache(self.env, flush=True)
        self.assertEqual(test_filter.domain, "[('renamed_name', '=', 'test')]")
        self.assertEqual(
            test_filter.context,
            (
                "{'group_by': ['date_start:year', 'date_start:month', 'renamed_name'], "
                "'graph_groupbys': ['date_start:week']}"
            ),
        )
        self.assertEqual(
            test_filter_2.context,
            (
                '{"group_by": ["date_start:quarter", "start_date_2"], '
                "'pivot_row_groupby': ['date_start:iso_week_number'], "
                "'graph_measure':'renamed_name'}"
            ),
        )

    def test_lift_constraints(self):
        self.env.cr.execute("SAVEPOINT test")
        with self.assertRaises(psycopg2.errors.DependentObjectsStillExist):
            openupgrade.lift_constraints(
                self.env.cr,
                "res_partner",
                "id",
            )
        self.env.cr.execute("ROLLBACK TO SAVEPOINT test")
        self.env.cr.execute("SAVEPOINT test")
        admin_partner = self.env.ref("base.user_admin").partner_id
        with self.assertRaises(psycopg2.errors.ForeignKeyViolation):
            self.env.cr.execute(
                "DELETE FROM res_partner WHERE id=%s", (admin_partner.id,)
            )
        self.env.cr.execute("ROLLBACK TO SAVEPOINT test")
        self.env.cr.execute("SAVEPOINT test")
        openupgrade.lift_constraints(
            self.env.cr,
            "res_partner",
            "id",
            cascade=True,
        )
        self.env.cr.execute("DELETE FROM res_partner WHERE id=%s", (admin_partner.id,))
        self.assertFalse(admin_partner.exists())
        self.env.cr.execute("ROLLBACK TO SAVEPOINT test")

    def _create_table(self, table, *index_names):
        self.cr.execute('CREATE TABLE "%s" (old_column integer)' % table)
        for index_name in index_names:
            self.cr.execute(
                'CREATE INDEX "%s" ON "%s" (old_column)' % (index_name, table)
            )

    def _index_names(self, table):
        self.cr.execute(
            "SELECT indexname FROM pg_indexes WHERE tablename = %s", (table,)
        )
        return {row[0] for row in self.cr.fetchall()}

    def test_rename_columns(self):
        """Up to 16.0, the column's index takes the name of the new column"""
        if openupgrade.version_info[0] >= 17:
            self.skipTest("Odoo names the indexes another way from 17.0")
        table = "test_table"
        self._create_table(table, "test_table_old_column_index")
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new_column")]})
        self.assertEqual(self._index_names(table), {"test_table_new_column_index"})

    def test_rename_columns_index_on_expression(self):
        """Up to 16.0, an index on an expression of the column takes the new name
        too"""
        if openupgrade.version_info[0] >= 17:
            self.skipTest("Odoo names the indexes another way from 17.0")
        table = "test_table"
        self._create_table(table)
        self.cr.execute(
            'CREATE INDEX "test_table_old_column_index" ON "test_table" '
            "(abs(old_column))"
        )
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new_column")]})
        self.assertEqual(self._index_names(table), {"test_table_new_column_index"})

    def test_rename_columns_index_of_another_table(self):
        """The index of another table under the old index name keeps its name,
        also when the renamed column has an index of its own"""
        self.cr.execute('CREATE TABLE "test" (table_old_column integer)')
        self.cr.execute('CREATE INDEX "test_own_index" ON "test" (table_old_column)')
        self._create_table("test_table", "test_table_old_column_index")
        openupgrade.rename_columns(
            self.cr, {"test": [("table_old_column", "old_column")]}
        )
        self.assertEqual(
            self._index_names("test_table"), {"test_table_old_column_index"}
        )

    def test_rename_columns_index_of_another_column(self):
        """The index of another column under the old index name keeps its name,
        PostgreSQL having cut both names to the same 63 characters, also when the
        renamed column has an index of its own"""
        table = "table_whose_two_index_names_postgresql_cuts_the_same"
        self.cr.execute(
            'CREATE TABLE "%s" (old_column integer, old_column_2 integer)' % table
        )
        self.cr.execute('CREATE INDEX "test_own_index" ON "%s" (old_column)' % table)
        self.cr.execute(
            'CREATE INDEX "%s" ON "%s" (old_column_2)'
            % (table + "_old_column_2_index", table)
        )
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new")]})
        self.assertEqual(
            self._index_names(table), {table + "_old_column", "test_own_index"}
        )

    def test_rename_columns_index_named_by_16(self):
        """From 17.0, an index under its 16.0 name takes the 17.0 name"""
        if openupgrade.version_info[0] < 17:
            self.skipTest("Odoo names the indexes this way from 17.0")
        table = "test_table"
        self._create_table(table, "test_table_old_column_index")
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new_column")]})
        self.assertEqual(self._index_names(table), {"test_table__new_column_index"})

    def test_rename_columns_index_named_by_17(self):
        """An index under its 17.0 name takes the 17.0 name for the new column"""
        if openupgrade.version_info[0] < 17:
            self.skipTest("Odoo names the indexes this way from 17.0")
        table = "test_table"
        self._create_table(table, "test_table__old_column_index")
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new_column")]})
        self.assertEqual(self._index_names(table), {"test_table__new_column_index"})

    def test_rename_columns_two_indexes(self):
        """With an index under each name, the one under the 17.0 name is renamed"""
        if openupgrade.version_info[0] < 17:
            self.skipTest("Odoo names the indexes this way from 17.0")
        table = "test_table"
        self._create_table(
            table, "test_table_old_column_index", "test_table__old_column_index"
        )
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new_column")]})
        self.assertEqual(
            self._index_names(table),
            {"test_table_old_column_index", "test_table__new_column_index"},
        )

    def test_rename_columns_long_index_name(self):
        """From 17.0, an index under the 17.0 name Odoo shortened takes the
        shortened 17.0 name for the new column"""
        if openupgrade.version_info[0] < 17:
            self.skipTest("Odoo names the indexes this way from 17.0")
        # Past 63 characters, Odoo keeps the first 54 of the 17.0 name, here the
        # table's, and adds the crc32 of the whole name: 6951392f for old_column,
        # ab98a666 for new_column
        table = "table_whose_index_names_odoo_shortens_to_63_characters"
        self._create_table(table, table + "_6951392f")
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new_column")]})
        self.assertEqual(self._index_names(table), {table + "_ab98a666"})

    def test_rename_columns_long_index_name_v16(self):
        """From 17.0, an index under a 16.0 name that PostgreSQL cut to 63
        characters takes the shortened 17.0 name for the new column"""
        if openupgrade.version_info[0] < 17:
            self.skipTest("Odoo names the indexes this way from 17.0")
        # ab98a666 is the crc32 of new_column's 17.0 name, as in the test above
        table = "table_whose_index_names_odoo_shortens_to_63_characters"
        self._create_table(table, table + "_old_column_index")
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new_column")]})
        self.assertEqual(self._index_names(table), {table + "_ab98a666"})

    def test_rename_columns_index_of_another_table_named_by_17(self):
        """From 17.0, the index of another table under the old 17.0 name keeps its
        name, and the column's index under its 16.0 name takes the new one: names
        holding two underscores give both indexes one 17.0 name"""
        if openupgrade.version_info[0] < 17:
            self.skipTest("Odoo names the indexes this way from 17.0")
        self._create_table("test__table", "test__table__old_column_index")
        self.cr.execute('CREATE TABLE "test" (table__old_column integer)')
        self.cr.execute(
            'CREATE INDEX "test_table__old_column_index" ON "test" '
            "(table__old_column)"
        )
        openupgrade.rename_columns(
            self.cr, {"test": [("table__old_column", "new_column")]}
        )
        self.assertEqual(
            self._index_names("test__table"), {"test__table__old_column_index"}
        )
        self.assertEqual(self._index_names("test"), {"test__new_column_index"})

    def test_rename_columns_long_table_name(self):
        """A table with the longest name and no index keeps its name"""
        table = "table_whose_name_takes_the_63_characters_that_postgresql_allows"
        self._create_table(table)
        openupgrade.rename_columns(self.cr, {table: [("old_column", "new_column")]})
        self.assertTrue(openupgrade.table_exists(self.cr, table))

    def test_load_data(self):
        admin_user = self.env.ref("base.user_admin")

        def patched_file_open(path, *args, **kwargs):
            if path == "dummy_module/dummy.xml":
                result = StringIO(
                    """
                    <odoo>
                        <record id="base.user_admin" model="res.users">
                            <field name="name">Not Administrator</field>
                            <field name="signature">changed signature</field>
                        </record>
                    </odoo>
                    """
                )
            elif path == "dummy_module/dummy-transformation.xml":
                result = StringIO(
                    """
                    <odoo>
                        <xpath expr="//field[@name='name']" position="replace" />
                    </odoo>
                    """
                )
            elif path == "dummy_module/dummy-transformation2.xml":
                result = StringIO(
                    """
                    <odoo>
                        <xpath expr="//field[@name='name']" position="replace" />
                        <xpath expr="//field[@name='signature']" position="replace" />
                    </odoo>
                    """
                )
            result.name = "dummy.xml"
            return result

        env_or_cr = self.env if openupgrade.version_info[0] > 16 else self.cr

        with mock.patch("odoo.tools.file_open") as file_open:
            file_open.side_effect = patched_file_open

            openupgrade.load_data(env_or_cr, "dummy_module", "dummy.xml")
            self.assertEqual(admin_user.name, "Not Administrator")
            self.assertIn("changed signature", admin_user.signature)

            admin_user.name = "Administrator"
            admin_user.signature = "original signature"
            openupgrade.load_data(
                env_or_cr,
                "dummy_module",
                "dummy.xml",
                xml_transformation_filename="dummy-transformation.xml",
            )
            self.assertEqual(admin_user.name, "Administrator")
            self.assertIn("changed signature", admin_user.signature)

            admin_user.signature = "original signature"
            openupgrade.load_data(
                env_or_cr,
                "dummy_module",
                "dummy.xml",
                xml_transformation_filename="dummy-transformation2.xml",
            )
            self.assertEqual(admin_user.name, "Administrator")
            self.assertIn("original signature", admin_user.signature)

    def test_disable_invalid_filters(self):
        invalid_filter = self.env["ir.filters"].create(
            {
                "name": "Invalid filter",
                "domain": "[('nonexisting_field', '=', True)]",
                "model_id": "res.partner",
            }
        )
        self.assertTrue(invalid_filter.active)
        openupgrade.disable_invalid_filters(self.env)
        self.assertFalse(invalid_filter.active)
        invalid_filter.active = True
        for field in ("user_id", "user_ids"):
            if field in invalid_filter._fields:
                invalid_filter[field] = self.env.ref("base.user_admin")
        openupgrade.disable_invalid_filters(self.env)
        self.assertFalse(invalid_filter.active)

    def test_update_module_names(self):
        old = "dummy_module"
        new = "renamed_module"
        Mod = self.env["ir.module.module"]
        # Dummy module is installed
        Mod.update_list()
        dummy_module = Mod.search([("name", "=", old)])
        self.assertTrue(dummy_module, "Dummy module not found")
        dummy_module.button_immediate_install()
        self.assertEqual(dummy_module.state, "installed", "Dummy module not installed")
        # Rename dummy module using namespec
        openupgrade.update_module_names(self.cr, {old: new}.items())
        dummy_module = Mod.search([("name", "=", old)])
        renamed_module = Mod.search([("name", "=", new)])
        self.assertFalse(dummy_module)
        self.assertTrue(renamed_module)
        # Ensure invalid JSON raises an error
        with mock.patch.dict(
            os.environ,
            {"OPENUPGRADE_RENAMED_MODULES": "Invalid Json"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                openupgrade.update_module_names(
                    self.cr, {}.items(), environment_namespec=True
                )
        # Rename dummy module back into original name using namespec
        with mock.patch.dict(
            os.environ,
            {"OPENUPGRADE_RENAMED_MODULES": json.dumps({new: old})},
            clear=True,
        ):
            openupgrade.update_module_names(
                self.cr, {}.items(), environment_namespec=True
            )
        dummy_module = Mod.search([("name", "=", old)])
        renamed_module = Mod.search([("name", "=", new)])
        self.assertTrue(dummy_module)
        self.assertFalse(renamed_module)
        # Merge dummy module into base
        openupgrade.update_module_names(
            self.cr, {old: "base"}.items(), merge_modules=True
        )
        dummy_module = Mod.search([("name", "=", new)])
        renamed_module = Mod.search([("name", "=", old)])
        self.assertFalse(dummy_module)
        self.assertFalse(renamed_module)

    def _create_xml_id(self, record, name):
        self.env["ir.model.data"].create(
            {
                "module": "openupgradelib_tests",
                "name": name,
                "model": record._name,
                "res_id": record.id,
            }
        )
        return "openupgradelib_tests.%s" % name

    def test_add_inherits_parent_xmlids(self):
        """The missing XML ID of the partner of a user is added, but not when
        the partner already has one of its own, like the one of the admin."""
        user = self.env["res.users"].create(
            {"name": "Test user", "login": "test_inherits_parent_xmlids"}
        )
        xml_id = self._create_xml_id(user, "test_user")
        self.assertFalse(
            self.env.ref(xml_id + "_res_partner", raise_if_not_found=False)
        )
        imd_ids = openupgrade.add_inherits_parent_xmlids(
            self.cr, "res.users", "res.partner", "partner_id"
        )
        self.assertEqual(len(imd_ids), 1)
        imd = self.env["ir.model.data"].browse(imd_ids)
        self.assertEqual((imd.model, imd.res_id), ("res.partner", user.partner_id.id))
        self.assertEqual(self.env.ref(xml_id + "_res_partner"), user.partner_id)
        self.assertFalse(
            self.env.ref("base.user_admin_res_partner", raise_if_not_found=False)
        )
        self.assertEqual(
            openupgrade.add_inherits_parent_xmlids(
                self.cr, "res.users", "res.partner", "partner_id"
            ),
            [],
        )

    def test_delete_records_safely_by_xml_id(self):
        partner = self.env["res.partner"].create({"name": "Test partner"})
        child = self.env["res.partner"].create(
            {"name": "Test child partner", "parent_id": partner.id}
        )
        xml_id = self._create_xml_id(partner, "test_partner")
        openupgrade.delete_records_safely_by_xml_id(self.env, [xml_id])
        self.assertFalse(partner.exists())
        self.assertTrue(child.exists())
        self.assertFalse(self.env.ref(xml_id, raise_if_not_found=False))
        child.unlink()

    def test_delete_records_safely_by_xml_id_children(self):
        """The hierarchy is taken from the `_parent_name` model attribute, and
        the children are removed even if they don't have an XML-ID."""
        partner = self.env["res.partner"].create({"name": "Test partner"})
        child = self.env["res.partner"].create(
            {"name": "Test child partner", "parent_id": partner.id}
        )
        grandchild = self.env["res.partner"].create(
            {"name": "Test grandchild partner", "parent_id": child.id}
        )
        xml_id = self._create_xml_id(partner, "test_partner")
        grandchild_xml_id = self._create_xml_id(grandchild, "test_grandchild_partner")
        openupgrade.delete_records_safely_by_xml_id(
            self.env, [xml_id], delete_childs=True
        )
        self.assertFalse(partner.exists())
        self.assertFalse(child.exists())
        self.assertFalse(grandchild.exists())
        self.assertFalse(self.env.ref(grandchild_xml_id, raise_if_not_found=False))

    def test_delete_records_safely_by_xml_id_view_children(self):
        """Views are removed leaf first, as `inherit_id` is `ondelete=restrict`
        and its hierarchy is not declared in the model. The leaf first order
        has to be kept when records with and without an XML-ID are mixed."""
        view = self.env["ir.ui.view"].create(
            {
                "name": "Test view",
                "model": "res.partner",
                "arch": """<form><field name="name"/></form>""",
            }
        )
        child_view = self.env["ir.ui.view"].create(
            {
                "name": "Test child view",
                "model": "res.partner",
                "inherit_id": view.id,
                "arch": """
                    <field name="name" position="after">
                        <field name="function"/>
                    </field>
                """,
            }
        )
        grandchild_view = self.env["ir.ui.view"].create(
            {
                "name": "Test grandchild view",
                "model": "res.partner",
                "inherit_id": child_view.id,
                "arch": """
                    <field name="function" position="after">
                        <field name="ref"/>
                    </field>
                """,
            }
        )
        xml_id = self._create_xml_id(view, "test_view")
        child_xml_id = self._create_xml_id(child_view, "test_child_view")
        openupgrade.delete_records_safely_by_xml_id(
            self.env, [xml_id], delete_childs=True
        )
        self.assertFalse(view.exists())
        self.assertFalse(child_view.exists())
        self.assertFalse(grandchild_view.exists())
        self.assertFalse(self.env.ref(child_xml_id, raise_if_not_found=False))

    def test_delete_records_safely_by_xml_id_parent_field_name(self):
        """The parent field can be passed explicitly, and archived children
        are removed as well."""
        partner = self.env["res.partner"].create({"name": "Test partner"})
        child = self.env["res.partner"].create(
            {"name": "Test child partner", "parent_id": partner.id, "active": False}
        )
        xml_id = self._create_xml_id(partner, "test_partner")
        openupgrade.delete_records_safely_by_xml_id(
            self.env, [xml_id], delete_childs=True, parent_field_name="parent_id"
        )
        self.assertFalse(partner.exists())
        self.assertFalse(child.exists())

    def test_delete_records_safely_by_xml_id_no_hierarchy(self):
        """Models without a hierarchy are removed without complaining."""
        group = self.env["res.country.group"].create({"name": "Test country group"})
        xml_id = self._create_xml_id(group, "test_country_group")
        with self.assertLogs("OpenUpgrade", level="ERROR") as log_catcher:
            openupgrade.delete_records_safely_by_xml_id(
                self.env, [xml_id], delete_childs=True
            )
        self.assertIn("has no parent field", log_catcher.output[0])
        self.assertFalse(group.exists())

    def test_merge_records_sql(self):
        """
        Test openupgradelib.openupgrade_merge_records
        """
        main_company = self.env.ref("base.main_company")
        # create data that triggers the uniqueness constraint of a many2many relation
        # table when merging companies
        new_company = self.env["res.company"].create({"name": "new company"})
        new_user = self.env["res.users"].create(
            {
                "name": "User with only new company",
                "login": "user_new_company",
                "company_ids": [(6, 0, new_company.ids)],
                "company_id": new_company.id,
            }
        )
        self.env.user.write({"company_ids": [(4, new_company.id)]})
        self.assertEqual(new_user.company_ids, new_company)
        openupgrade.openupgrade_tools.invalidate_cache(self.env)
        # merge new_company into main_company
        with self.assertLogs("odoo.sql_db") as sql_db_logs:
            openupgradelib.openupgrade_merge_records.merge_records(
                self.env, "res.company", new_company.ids, main_company.id, method="sql"
            )
        expected_log = "(%d, %d) already exists." % (self.env.user.id, main_company.id)
        self.assertTrue(any(expected_log in output for output in sql_db_logs.output))
        openupgrade.openupgrade_tools.invalidate_cache(self.env)
        self.assertEqual(new_user.company_ids, main_company)

    def test_merge_records_orm(self):
        partner = self.env["res.partner"].create({"name": "Target partner"})
        duplicate = self.env["res.partner"].create({"name": "Duplicate partner"})
        child = self.env["res.partner"].create(
            {"name": "Contact", "parent_id": duplicate.id}
        )
        openupgradelib.openupgrade_merge_records.merge_records(
            self.env, "res.partner", duplicate.ids, partner.id
        )
        openupgrade.openupgrade_tools.invalidate_cache(self.env)
        self.assertFalse(duplicate.exists())
        self.assertEqual(child.parent_id, partner)

    def tearDown(self):
        super().tearDown()
        self.cr.close()
