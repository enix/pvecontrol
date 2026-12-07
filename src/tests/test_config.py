import importlib
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import confuse
import yaml
from click.testing import CliRunner

import pvecontrol as pvecontrol_module
from pvecontrol import pvecontrol
from pvecontrol.config import configtemplate, list_clusters, set_config

# pvecontrol/__init__.py does `from pvecontrol.config import config`, which
# overwrites the `config` attribute on the pvecontrol package with the LazyConfig
# instance. importlib.import_module resolves via sys.modules directly, bypassing
# that shadowing, and returns the actual module.
config_module = importlib.import_module("pvecontrol.config")


def _make_cluster(name, node=None, vm=None, storage=None):
    c = MagicMock()
    c.name = name
    c.node = node if node is not None else {}
    c.vm = vm if vm is not None else {}
    c.storage = storage if storage is not None else {}
    return c


def _make_validconfig(cluster_names):
    vc = MagicMock()
    vc.clusters = [_make_cluster(n) for n in cluster_names]
    vc.node = {"cpufactor": 2.5, "memoryminimum": 8589934592}
    vc.vm = {"max_last_backup": 1500}
    vc.storage = {"diskminimum": 10737418240}
    return vc


class TestLoadConfigErrors(unittest.TestCase):

    def test_config_read_error(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.side_effect = confuse.ConfigReadError("config.yaml")
            with self.assertRaises(SystemExit) as cm:
                list_clusters()
            self.assertEqual(cm.exception.code, 1)

    def test_not_found_error(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.side_effect = confuse.NotFoundError()
            with self.assertRaises(SystemExit) as cm:
                list_clusters()
            self.assertEqual(cm.exception.code, 1)

    def test_config_type_error(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.side_effect = confuse.ConfigTypeError()
            with self.assertRaises(SystemExit) as cm:
                list_clusters()
            self.assertEqual(cm.exception.code, 1)


class TestListClusters(unittest.TestCase):

    def test_empty(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = _make_validconfig([])
            self.assertEqual(list_clusters(), [])

    def test_returns_names(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = _make_validconfig(["prod", "staging"])
            self.assertEqual(list_clusters(), ["prod", "staging"])


class TestSetConfig(unittest.TestCase):

    def test_case_insensitive_lower_input(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = _make_validconfig(["PROD"])
            result = set_config("prod")
            self.assertEqual(result.name, "PROD")

    def test_case_insensitive_upper_input(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = _make_validconfig(["prod"])
            result = set_config("PROD")
            self.assertEqual(result.name, "prod")

    def test_exact_match(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = _make_validconfig(["prod"])
            result = set_config("prod")
            self.assertEqual(result.name, "prod")

    def test_not_found(self):
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = _make_validconfig(["prod", "staging"])
            with self.assertRaises(SystemExit) as cm:
                set_config("unknown")
            self.assertEqual(cm.exception.code, 1)

    def test_ambiguous_names(self):
        vc = MagicMock()
        vc.clusters = [_make_cluster("prod"), _make_cluster("PROD")]
        vc.node = {}
        vc.vm = {}
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = vc
            with self.assertRaises(SystemExit) as cm:
                set_config("prod")
            self.assertEqual(cm.exception.code, 1)

    def test_ambiguous_names_error_lists_conflicts(self):
        vc = MagicMock()
        vc.clusters = [_make_cluster("prod"), _make_cluster("PROD")]
        vc.node = {}
        vc.vm = {}
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = vc
            with self.assertLogs("root", level="ERROR") as log:
                with self.assertRaises(SystemExit):
                    set_config("prod")
            self.assertTrue(any("prod" in msg and "PROD" in msg for msg in log.output))


class TestSetConfigDefaults(unittest.TestCase):

    def _set_config(self, node=None, vm=None, storage=None):
        vc = _make_validconfig([])
        vc.clusters = [_make_cluster("prod", node=node, vm=vm, storage=storage)]
        with patch.object(config_module, "config") as mock_config:
            mock_config.get.return_value = vc
            return set_config("prod")

    def test_global_defaults_fill_missing_keys(self):
        result = self._set_config()
        self.assertEqual(result.node, {"cpufactor": 2.5, "memoryminimum": 8589934592})
        self.assertEqual(result.vm, {"max_last_backup": 1500})
        self.assertEqual(result.storage, {"diskminimum": 10737418240})

    def test_global_defaults_fill_none_keys(self):
        result = self._set_config(node={"cpufactor": None, "memoryminimum": None})
        self.assertEqual(result.node, {"cpufactor": 2.5, "memoryminimum": 8589934592})

    def test_cluster_values_override_global(self):
        result = self._set_config(node={"cpufactor": 4.0, "memoryminimum": 1024}, vm={"max_last_backup": 60})
        self.assertEqual(result.node, {"cpufactor": 4.0, "memoryminimum": 1024})
        self.assertEqual(result.vm, {"max_last_backup": 60})

    def test_cluster_storage_overrides_global(self):
        self.assertEqual(self._set_config(storage={"diskminimum": 0}).storage, {"diskminimum": 0})
        self.assertEqual(self._set_config(storage={"diskminimum": None}).storage, {"diskminimum": 10737418240})

    def test_cluster_zero_values_are_kept(self):
        result = self._set_config(node={"memoryminimum": 0}, vm={"max_last_backup": 0})
        self.assertEqual(result.node["memoryminimum"], 0)
        self.assertEqual(result.vm["max_last_backup"], 0)


def _make_temp_config(overrides=None):
    content = {
        "clusters": [{"name": "test", "host": "127.0.0.1", "user": "root@pam", "password": "secret"}],
        "node": {"cpufactor": 2.5, "memoryminimum": 8589934592},
        "vm": {"max_last_backup": 1500},
        "storage": {"diskminimum": 10737418240},
    }
    if overrides:
        content.update(overrides)
    with tempfile.NamedTemporaryFile(suffix=".yaml", mode="w", delete=False) as f:
        yaml.dump(content, f)
        return f.name


class TestSetConfigDebugLog(unittest.TestCase):

    def test_debug_log_masks_secrets_of_every_cluster(self):
        config_path = _make_temp_config(
            {
                "clusters": [
                    {"name": "test", "host": "127.0.0.1", "user": "root@pam", "password": "S3cretPwd"},
                    {
                        "name": "other",
                        "host": "127.0.0.2",
                        "user": "ci@pve",
                        "token_name": "ci",
                        "token_value": "S3cretTok",
                    },
                ]
            }
        )
        try:
            cfg = confuse.Configuration("pvecontrol_test", read=False)
            cfg.set_file(config_path)
            with patch.object(config_module, "config", cfg), self.assertLogs("root", level="DEBUG") as log:
                clusterconfig = set_config("test")
            assert clusterconfig.password == "S3cretPwd"
            assert "S3cret" not in "\n".join(log.output)
        finally:
            os.unlink(config_path)


class TestConfigFileOption(unittest.TestCase):

    def test_config_option_calls_set_file(self):
        config_path = _make_temp_config()
        try:
            runner = CliRunner()
            with (
                patch.object(pvecontrol_module, "config") as mock_config,
                patch("pvecontrol.actions.cluster.PVECluster.create_from_config", side_effect=SystemExit(0)),
            ):
                runner.invoke(pvecontrol, ["--config", config_path, "--cluster", "test", "status"])
            mock_config.set_file.assert_called_once_with(config_path)
        finally:
            os.unlink(config_path)

    def _invoke_with_env(self, env):
        """Run status with the given environment, the way main() does, and return the config and cluster used"""
        with (
            patch.object(pvecontrol_module, "config") as mock_config,
            patch("pvecontrol.actions.cluster.PVECluster.create_from_config", side_effect=SystemExit(0)) as create,
        ):
            CliRunner().invoke(pvecontrol, ["status"], env=env, auto_envvar_prefix="PVECONTROL")
        cluster = create.call_args.args[0] if create.called else None
        return mock_config, cluster

    def test_prefixed_environment_variables(self):
        config_path = _make_temp_config()
        try:
            mock_config, cluster = self._invoke_with_env(
                {"PVECONTROL_CONFIG": config_path, "PVECONTROL_CLUSTER": "test"}
            )
            mock_config.set_file.assert_called_once_with(config_path)
            assert cluster == "test"
        finally:
            os.unlink(config_path)

    def test_unprefixed_environment_variables_are_ignored(self):
        # CLUSTER or CONFIG may be set for something else in the environment
        config_path = _make_temp_config()
        try:
            mock_config, cluster = self._invoke_with_env(
                {"CONFIG": config_path, "CLUSTER": "other", "PVECONTROL_CLUSTER": "test"}
            )
            mock_config.set_file.assert_not_called()
            assert cluster == "test"
        finally:
            os.unlink(config_path)

    def test_config_option_skips_user_config(self):
        # The given file must be layered on the packaged defaults only (user=False),
        # otherwise confuse merges the user config underneath and keys absent from the
        # given file leak in from ~/.config/pvecontrol/config.yaml.
        config_path = _make_temp_config()
        try:
            runner = CliRunner()
            with (
                patch.object(pvecontrol_module, "config") as mock_config,
                patch("pvecontrol.actions.cluster.PVECluster.create_from_config", side_effect=SystemExit(0)),
            ):
                runner.invoke(pvecontrol, ["--config", config_path, "--cluster", "test", "status"])
            mock_config.read.assert_called_once_with(user=False, defaults=True)
        finally:
            os.unlink(config_path)

    def test_no_config_option_skips_set_file(self):
        runner = CliRunner()
        with (
            patch.object(pvecontrol_module, "config") as mock_config,
            patch("pvecontrol.actions.cluster.PVECluster.create_from_config", side_effect=SystemExit(0)),
        ):
            runner.invoke(pvecontrol, ["--cluster", "test", "status"])
        mock_config.set_file.assert_not_called()
        mock_config.read.assert_not_called()

    def test_autodetect_no_cluster_error_references_custom_config(self):
        # When autodetection finds no cluster, the error must point at the file
        # passed with --config, not at the default user config path.
        config_path = _make_temp_config({"clusters": []})
        try:
            runner = CliRunner()
            with self.assertLogs("root", level="ERROR") as log:
                runner.invoke(pvecontrol, ["--config", config_path, "status"], env={"PVECONTROL_CLUSTER": None})
            assert any(config_path in msg for msg in log.output)
        finally:
            os.unlink(config_path)

    def test_unreadable_config_file_exits_with_an_error(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("clusters:\n  - name: test\n    password: a: b\n")
        try:
            runner = CliRunner()
            with self.assertLogs("root", level="ERROR") as log:
                result = runner.invoke(pvecontrol, ["--config", f.name, "--cluster", "test", "status"])
            assert result.exit_code == 1
            assert any("Cannot read configuration file" in msg and f.name in msg for msg in log.output)
        finally:
            os.unlink(f.name)

    def test_custom_config_file_has_highest_priority(self):
        config_path = _make_temp_config()
        try:
            cfg = confuse.Configuration("pvecontrol_test", read=False)
            cfg.set_file(config_path)
            assert cfg.sources[0].filename == config_path
        finally:
            os.unlink(config_path)

    def test_custom_config_values_are_loaded(self):
        config_path = _make_temp_config({"node": {"cpufactor": 99.0, "memoryminimum": 8589934592}})
        try:
            cfg = confuse.Configuration("pvecontrol_test", read=False)
            cfg.set_file(config_path)
            result = cfg.get(configtemplate)
            assert result.node["cpufactor"] == 99.0
        finally:
            os.unlink(config_path)
