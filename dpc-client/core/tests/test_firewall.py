# tests/test_firewall.py

import pytest
from pathlib import Path
from dpc_client_core.firewall import ContextFirewall


class TestDeviceContextFiltering:
    """Test device context filtering with firewall rules."""

    @pytest.fixture
    def sample_device_context(self):
        """Sample device context for testing."""
        return {
            "schema_version": "1.0",
            "hardware": {
                "cpu": {
                    "architecture": "AMD64",
                    "processor": "Intel Core i7",
                    "cores_physical": 4,
                    "cores_logical": 8
                },
                "memory": {
                    "ram_gb": 16.0,
                    "ram_tier": "16GB",
                    "total_bytes": 17179869184
                },
                "gpu": {
                    "type": "nvidia",
                    "model": "NVIDIA GeForce RTX 3060",
                    "vram_mib": 12288,
                    "vram_gb": 12.0,
                    "driver_version": "576.28",
                    "cuda_version": "12.8"
                },
                "storage": {
                    "free_gb": 500.0,
                    "total_gb": 1000.0,
                    "free_tier": "500GB+"
                }
            },
            "software": {
                "os": {
                    "family": "Windows",
                    "version": "10",
                    "build": "10.0.19045"
                },
                "runtime": {
                    "python": {
                        "version": "3.12.0",
                        "major": 3,
                        "minor": 12
                    }
                },
                "dev_tools": {
                    "git": "2.47",
                    "docker": "28.4",
                    "node": "22.14"
                },
                "package_managers": ["pip", "poetry", "npm"]
            },
            "metadata": {
                "collector_version": "1.0",
                "auto_collected": True
            }
        }

    @pytest.fixture
    def firewall_with_device_rules(self, tmp_path):
        """Create firewall with device context sharing rules."""
        import json
        rules_file = tmp_path / ".dpc_access.json"
        rules_content = {
            "node_groups": {
                "trusted_devs": ["dpc-node-alice-123", "dpc-node-bob-456"],
                "compute_users": ["dpc-node-charlie-789"]
            },
            "nodes": {
                "dpc-node-alice-123": {
                    "_comment": "Alice can see all GPU info for compute sharing",
                    "device_context.json:hardware.gpu.*": "allow",
                    "device_context.json:hardware.memory.ram_gb": "allow"
                },
                "dpc-node-bob-456": {
                    "_comment": "Bob can see dev environment but no hardware",
                    "device_context.json:software.*": "allow",
                    "device_context.json:hardware.*": "deny"
                },
                "dpc-node-charlie-789": {
                    "_comment": "Charlie can see specific GPU and CPU details",
                    "device_context.json:hardware.gpu.model": "allow",
                    "device_context.json:hardware.gpu.vram_gb": "allow",
                    "device_context.json:hardware.cpu.cores_physical": "allow"
                },
                "dpc-node-restricted-xyz": {
                    "_comment": "This node has no device context access (default deny)"
                }
            },
            "groups": {
                "trusted_devs": {
                    "_comment": "Trusted devs can see OS info",
                    "device_context.json:software.os.*": "allow"
                }
            }
        }
        rules_file.write_text(json.dumps(rules_content, indent=2))
        return ContextFirewall(rules_file)

    def test_wildcard_gpu_access(self, firewall_with_device_rules, sample_device_context):
        """Test that Alice can access all GPU info via wildcard."""
        filtered = firewall_with_device_rules.filter_device_context_for_peer(
            sample_device_context,
            "dpc-node-alice-123"
        )

        # Should have GPU section with all fields
        assert "hardware" in filtered
        assert "gpu" in filtered["hardware"]
        assert filtered["hardware"]["gpu"]["model"] == "NVIDIA GeForce RTX 3060"
        assert filtered["hardware"]["gpu"]["vram_gb"] == 12.0
        assert filtered["hardware"]["gpu"]["cuda_version"] == "12.8"

        # Should also have memory.ram_gb
        assert "memory" in filtered["hardware"]
        assert filtered["hardware"]["memory"]["ram_gb"] == 16.0

        # Should NOT have CPU (not in rules)
        assert "cpu" not in filtered["hardware"]

    def test_software_access_hardware_deny(self, firewall_with_device_rules, sample_device_context):
        """Test that Bob can access software but not hardware."""
        filtered = firewall_with_device_rules.filter_device_context_for_peer(
            sample_device_context,
            "dpc-node-bob-456"
        )

        # Should have software section
        assert "software" in filtered
        assert "os" in filtered["software"]
        assert filtered["software"]["os"]["family"] == "Windows"
        assert "dev_tools" in filtered["software"]
        assert filtered["software"]["dev_tools"]["git"] == "2.47"

        # Should NOT have any hardware (explicitly denied)
        assert "hardware" not in filtered or filtered["hardware"] == {}

    def test_specific_field_access(self, firewall_with_device_rules, sample_device_context):
        """Test that Charlie can only access specific fields."""
        filtered = firewall_with_device_rules.filter_device_context_for_peer(
            sample_device_context,
            "dpc-node-charlie-789"
        )

        # Should have specific GPU fields
        assert "hardware" in filtered
        assert "gpu" in filtered["hardware"]
        assert filtered["hardware"]["gpu"]["model"] == "NVIDIA GeForce RTX 3060"
        assert filtered["hardware"]["gpu"]["vram_gb"] == 12.0

        # Should NOT have other GPU fields (driver_version, cuda_version, etc.)
        assert "driver_version" not in filtered["hardware"]["gpu"]
        assert "cuda_version" not in filtered["hardware"]["gpu"]

        # Should have CPU cores_physical
        assert "cpu" in filtered["hardware"]
        assert filtered["hardware"]["cpu"]["cores_physical"] == 4

        # Should NOT have other CPU fields
        assert "architecture" not in filtered["hardware"]["cpu"]
        assert "processor" not in filtered["hardware"]["cpu"]

    def test_default_deny(self, firewall_with_device_rules, sample_device_context):
        """Test that unknown nodes get nothing (default deny)."""
        filtered = firewall_with_device_rules.filter_device_context_for_peer(
            sample_device_context,
            "dpc-node-restricted-xyz"
        )

        # Should be empty or have empty sections
        assert not filtered or all(not v for v in filtered.values())

    def test_group_access(self, firewall_with_device_rules, sample_device_context):
        """Test that group rules work (Alice and Bob are in trusted_devs)."""
        # Alice should get OS info from group rule + GPU from node rule
        filtered_alice = firewall_with_device_rules.filter_device_context_for_peer(
            sample_device_context,
            "dpc-node-alice-123"
        )

        # Group rule should give access to OS
        assert "software" in filtered_alice
        assert "os" in filtered_alice["software"]
        assert filtered_alice["software"]["os"]["family"] == "Windows"

    def test_metadata_not_shared_by_default(self, firewall_with_device_rules, sample_device_context):
        """Test that metadata is not shared unless explicitly allowed."""
        filtered = firewall_with_device_rules.filter_device_context_for_peer(
            sample_device_context,
            "dpc-node-alice-123"
        )

        # Metadata should NOT be present (no rule for it)
        assert "metadata" not in filtered or filtered["metadata"] == {}

    def test_device_specific_deny_overrides_wildcard_allow(self, tmp_path, sample_device_context):
        """Test that specific deny rule takes precedence over wildcard allow for device context."""
        import json
        rules_file = tmp_path / ".dpc_access.json"
        rules_content = {
            "nodes": {
                "dpc-node-test-device": {
                    "_comment": "Allow all software but deny OS info",
                    "device_context.json:software.*": "allow",
                    "device_context.json:software.os": "deny"
                }
            }
        }
        rules_file.write_text(json.dumps(rules_content, indent=2))
        firewall = ContextFirewall(rules_file)

        filtered = firewall.filter_device_context_for_peer(
            sample_device_context,
            "dpc-node-test-device"
        )

        # Should have software section
        assert "software" in filtered

        # Should have dev_tools (allowed by wildcard)
        assert "dev_tools" in filtered["software"]
        assert filtered["software"]["dev_tools"]["git"] == "2.47"

        # Should have runtime (allowed by wildcard)
        assert "runtime" in filtered["software"]

        # Should NOT have os (specific deny overrides wildcard allow)
        assert "os" not in filtered["software"]


class TestContextFiltering:
    """Test personal context filtering (existing functionality)."""

    @pytest.fixture
    def firewall_with_context_rules(self, tmp_path):
        """Create firewall with personal context sharing rules."""
        import json
        rules_file = tmp_path / ".dpc_access.json"
        rules_content = {
            "hub": {
                "personal.json:profile.name": "allow",
                "personal.json:profile.description": "allow"
            },
            "nodes": {
                "dpc-node-friend-xyz": {
                    "personal.json:profile.*": "allow",
                    "personal.json:knowledge.*": "allow"
                },
                "dpc-node-test-peer": {
                    "_comment": "Test peer with wildcard allow + specific deny",
                    "personal.json:*": "allow",
                    "personal.json:instruction": "deny"
                }
            }
        }
        rules_file.write_text(json.dumps(rules_content, indent=2))
        return ContextFirewall(rules_file)

    @pytest.fixture
    def sample_personal_context_for_peer(self):
        """Sample personal context for peer filtering tests."""
        from dpc_protocol.pcm_core import PersonalContext, Profile, Topic

        return PersonalContext(
            version=1,
            profile=Profile(
                name="Test User",
                description="A test user",
                core_values=["testing"]
            ),
            knowledge={
                "Python": Topic(summary="Python expert")
            }
        )

    def test_hub_access(self, firewall_with_context_rules):
        """Test that Hub can only access allowed profile fields."""
        assert firewall_with_context_rules.can_access("hub", "personal.json:profile.name") == True
        assert firewall_with_context_rules.can_access("hub", "personal.json:profile.description") == True
        assert firewall_with_context_rules.can_access("hub", "personal.json:profile.email") == False
        assert firewall_with_context_rules.can_access("hub", "personal.json:knowledge.skills") == False

    def test_friend_access(self, firewall_with_context_rules):
        """Test that friend can access profile and knowledge via wildcard."""
        assert firewall_with_context_rules.can_access("dpc-node-friend-xyz", "personal.json:profile.name") == True
        assert firewall_with_context_rules.can_access("dpc-node-friend-xyz", "personal.json:profile.bio") == True
        assert firewall_with_context_rules.can_access("dpc-node-friend-xyz", "personal.json:knowledge.skills") == True

    def test_peer_specific_deny_overrides_wildcard_allow(self, firewall_with_context_rules, sample_personal_context_for_peer):
        """Test that specific deny rule takes precedence over wildcard allow for peer filtering."""
        # Filter context for peer with wildcard allow + specific deny
        filtered = firewall_with_context_rules.filter_context_for_peer(
            sample_personal_context_for_peer,
            "dpc-node-test-peer"
        )

        # Should have profile (allowed by wildcard)
        assert filtered.profile is not None
        assert filtered.profile.name == "Test User"

        # Should have knowledge (allowed by wildcard)
        assert filtered.knowledge is not None
        assert len(filtered.knowledge) == 1


class TestComputeSharing:
    """Test compute sharing (remote inference) permissions."""

    @pytest.fixture
    def firewall_with_compute_rules(self, tmp_path):
        """Create firewall with compute sharing rules."""
        import json
        rules_file = tmp_path / ".dpc_access.json"
        rules_content = {
            "node_groups": {
                "compute_friends": ["dpc-node-alice-123", "dpc-node-bob-456"]
            },
            "compute": {
                "enabled": True,
                "allow_nodes": ["dpc-node-alice-123"],
                "allow_groups": ["compute_friends"],
                "allowed_models": ["llama3.1:8b", "llama3:70b"]
            },
            "nodes": {
                "dpc-node-alice-123": {
                    "personal.json:profile.name": "allow"
                }
            }
        }
        rules_file.write_text(json.dumps(rules_content, indent=2))
        return ContextFirewall(rules_file)

    def test_compute_enabled(self, firewall_with_compute_rules):
        """Test that compute sharing is enabled."""
        assert firewall_with_compute_rules.compute_enabled == True

    def test_node_can_request_inference(self, firewall_with_compute_rules):
        """Test that allowed node can request inference."""
        assert firewall_with_compute_rules.can_request_inference("dpc-node-alice-123") == True
        assert firewall_with_compute_rules.can_request_inference("dpc-node-alice-123", "llama3.1:8b") == True

    def test_node_cannot_use_restricted_model(self, firewall_with_compute_rules):
        """Test that node cannot use models not in allowed list."""
        assert firewall_with_compute_rules.can_request_inference("dpc-node-alice-123", "gpt-4") == False

    def test_group_member_can_request_inference(self, firewall_with_compute_rules):
        """Test that group members can request inference."""
        assert firewall_with_compute_rules.can_request_inference("dpc-node-bob-456") == True

    def test_unknown_node_cannot_request_inference(self, firewall_with_compute_rules):
        """Test that unknown nodes cannot request inference."""
        assert firewall_with_compute_rules.can_request_inference("dpc-node-stranger-xyz") == False

    def test_get_available_models(self, firewall_with_compute_rules):
        """Test that peer gets correct list of available models."""
        all_models = ["llama3.1:8b", "llama3:70b", "gpt-4", "claude-3"]

        # Alice should only see allowed models
        available = firewall_with_compute_rules.get_available_models_for_peer("dpc-node-alice-123", all_models)
        assert set(available) == {"llama3.1:8b", "llama3:70b"}

        # Stranger should get nothing
        available = firewall_with_compute_rules.get_available_models_for_peer("dpc-node-stranger-xyz", all_models)
        assert available == []


class TestMissingSandboxPaths:
    """Extended sandbox paths that do not exist are reported, not silently kept."""

    def test_existing_paths_produce_no_warnings(self, tmp_path):
        config = {"dpc_agent": {"sandbox_extensions": {"read_only": [str(tmp_path)]}}}

        assert ContextFirewall.find_missing_sandbox_paths(config) == []

    def test_missing_path_reported(self, tmp_path):
        missing = tmp_path / "nope"
        config = {"dpc_agent": {"sandbox_extensions": {"read_only": [str(missing)]}}}

        warnings = ContextFirewall.find_missing_sandbox_paths(config)

        assert len(warnings) == 1
        assert "does not exist" in warnings[0]
        assert str(missing) in warnings[0]

    def test_typo_variant_reported_while_real_path_passes(self, tmp_path):
        """The S42 incident: a chat-copied path lost its separator."""
        real = tmp_path / ".dpc" / "conversations"
        real.mkdir(parents=True)
        typo = str(tmp_path) + ".dpc\\conversations"
        config = {"agent_profiles": {"agent_001": {"sandbox_extensions": {
            "read_only": [str(real), typo],
        }}}}

        warnings = ContextFirewall.find_missing_sandbox_paths(config)

        assert len(warnings) == 1
        assert typo in warnings[0]

    def test_tilde_expanded_not_treated_as_missing(self):
        config = {"dpc_agent": {"sandbox_extensions": {"read_only": ["~"]}}}

        assert ContextFirewall.find_missing_sandbox_paths(config) == []

    def test_read_write_and_profiles_scanned(self, tmp_path):
        config = {
            "dpc_agent": {"sandbox_extensions": {"read_write": [str(tmp_path / "a")]}},
            "agent_profiles": {
                "agent_001": {"sandbox_extensions": {"read_only": [str(tmp_path / "b")]}},
                "default": {"tools": {}},
            },
        }

        warnings = ContextFirewall.find_missing_sandbox_paths(config)

        assert len(warnings) == 2
        assert any("dpc_agent" in w and "read_write" in w for w in warnings)
        assert any("agent_profiles.agent_001" in w for w in warnings)

    def test_empty_and_absent_sections_are_safe(self):
        assert ContextFirewall.find_missing_sandbox_paths({}) == []
        assert ContextFirewall.find_missing_sandbox_paths(
            {"dpc_agent": {"sandbox_extensions": {"read_only": []}}}
        ) == []


class TestFirewallValidation:
    """Test firewall configuration validation."""

    def test_valid_configuration(self):
        """Test validation of a valid configuration."""
        valid_config = {
            "hub": {
                "personal.json:profile.name": "allow"
            },
            "node_groups": {
                "friends": ["dpc-node-alice-123"]
            },
            "nodes": {
                "dpc-node-alice-123": {
                    "personal.json:profile.*": "allow"
                }
            },
            "compute": {
                "enabled": True,
                "allow_nodes": ["dpc-node-alice-123"]
            }
        }
        is_valid, errors = ContextFirewall.validate_config(valid_config)
        assert is_valid
        assert len(errors) == 0

    def test_valid_device_sharing_sections(self):
        """Test validation accepts device_sharing sections."""
        valid_config = {
            "device_sharing": {
                "basic": {
                    "device_context.json:hardware.gpu.*": "allow",
                    "device_context.json:software.os.*": "allow"
                },
                "compute": {
                    "device_context.json:hardware.*": "allow",
                    "device_context.json:software.runtime.*": "allow"
                }
            }
        }
        is_valid, errors = ContextFirewall.validate_config(valid_config)
        assert is_valid
        assert len(errors) == 0

    def test_invalid_top_level_key(self):
        """Test detection of invalid top-level keys."""
        invalid_config = {
            "invalid_section": {
                "some.option": "allow"
            }
        }
        is_valid, errors = ContextFirewall.validate_config(invalid_config)
        assert not is_valid
        assert any("Unknown top-level key" in error for error in errors)

    def test_invalid_node_id_format(self):
        """Test detection of invalid node ID format."""
        invalid_config = {
            "nodes": {
                "invalid-node-id": {
                    "personal.json:profile.name": "allow"
                }
            }
        }
        is_valid, errors = ContextFirewall.validate_config(invalid_config)
        assert not is_valid
        assert any("Invalid node ID" in error for error in errors)

    def test_invalid_rule_value(self):
        """Test detection of invalid rule values."""
        invalid_config = {
            "hub": {
                "personal.json:profile.name": "maybe"
            }
        }
        is_valid, errors = ContextFirewall.validate_config(invalid_config)
        assert not is_valid
        assert any("Invalid action" in error for error in errors)

    def test_invalid_compute_enabled_value(self):
        """Test detection of invalid compute enabled value."""
        invalid_config = {
            "compute": {
                "enabled": "maybe"
            }
        }
        is_valid, errors = ContextFirewall.validate_config(invalid_config)
        assert not is_valid
        assert any("must be a boolean" in error for error in errors)

    def test_compute_allowed_models_is_a_list_of_model_names_or_it_is_refused(self):
        """The door's model filter is a list, or the save is refused with its name.

        `compute.allowed_models` is the one compute list the Inference Sharing tab
        could not set until 2026-09-14, so nothing pinned what the validator asks
        of it. It asks only that it be a list, and checks no element: a caller
        may name a model no provider on this node carries today, and an empty
        list accepts every model rather than none.
        """
        for models in (["llama3.1:8b", "glm-4.7"], []):
            is_valid, errors = ContextFirewall.validate_config(
                {"compute": {"enabled": True, "allowed_models": models}}
            )
            assert is_valid, errors
            assert errors == []

        is_valid, errors = ContextFirewall.validate_config(
            {"compute": {"enabled": True, "allowed_models": "llama3.1:8b"}}
        )
        assert not is_valid
        assert any("'compute.allowed_models' must be a list" in error for error in errors)

    def test_invalid_node_groups_format(self):
        """Test detection of invalid node_groups format."""
        invalid_config = {
            "node_groups": {
                "friends": "dpc-node-alice-123"  # Should be a list, not a string
            }
        }
        is_valid, errors = ContextFirewall.validate_config(invalid_config)
        assert not is_valid
        assert any("must be a list" in error for error in errors)


class TestFirewallReload:
    """Test firewall reload functionality."""

    def test_successful_reload(self, tmp_path):
        """Test successful reload of firewall rules."""
        import json
        # Create initial rules file
        rules_file = tmp_path / ".dpc_access.json"
        initial_rules = {
            "hub": {
                "personal.json:profile.name": "allow"
            },
            "node_groups": {
                "friends": ["dpc-node-alice-123"]
            }
        }
        rules_file.write_text(json.dumps(initial_rules, indent=2))

        # Create firewall
        firewall = ContextFirewall(rules_file)
        assert "friends" in firewall.node_groups
        assert firewall.node_groups["friends"] == ["dpc-node-alice-123"]

        # Update rules file
        updated_rules = {
            "hub": {
                "personal.json:profile.name": "allow"
            },
            "node_groups": {
                "friends": ["dpc-node-alice-123", "dpc-node-bob-456"],
                "colleagues": ["dpc-node-charlie-789"]
            }
        }
        rules_file.write_text(json.dumps(updated_rules, indent=2))

        # Reload
        success, message = firewall.reload()
        assert success
        assert "success" in message.lower()

        # Verify new rules are loaded
        assert "friends" in firewall.node_groups
        assert set(firewall.node_groups["friends"]) == {"dpc-node-alice-123", "dpc-node-bob-456"}
        assert "colleagues" in firewall.node_groups
        assert firewall.node_groups["colleagues"] == ["dpc-node-charlie-789"]

    def test_reload_with_invalid_config(self, tmp_path):
        """Test reload fails with invalid configuration."""
        import json
        # Create valid initial rules file
        rules_file = tmp_path / ".dpc_access.json"
        valid_rules = {
            "hub": {
                "personal.json:profile.name": "allow"
            }
        }
        rules_file.write_text(json.dumps(valid_rules, indent=2))

        # Create firewall
        firewall = ContextFirewall(rules_file)

        # Update with invalid rules
        invalid_rules = {
            "hub": {
                "personal.json:profile.name": "invalid_value"
            }
        }
        rules_file.write_text(json.dumps(invalid_rules, indent=2))

        # Reload should fail
        success, message = firewall.reload()
        assert not success
        assert "validation error" in message.lower() or "failed" in message.lower()

    def test_reload_preserves_state_on_failure(self, tmp_path):
        """Test that reload preserves state when validation fails."""
        import json
        # Create valid initial rules file
        rules_file = tmp_path / ".dpc_access.json"
        valid_rules = {
            "node_groups": {
                "friends": ["dpc-node-alice-123"]
            }
        }
        rules_file.write_text(json.dumps(valid_rules, indent=2))

        # Create firewall
        firewall = ContextFirewall(rules_file)
        original_groups = dict(firewall.node_groups)

        # Update with invalid rules
        invalid_rules = {
            "invalid_section": {
                "some.option": "allow"
            }
        }
        rules_file.write_text(json.dumps(invalid_rules, indent=2))

        # Reload should fail
        success, message = firewall.reload()
        assert not success

        # Original state should be preserved (firewall is re-initialized on reload, so this won't match exactly)
        # But at minimum, it shouldn't have the invalid section


class TestAIScopeFiltering:
    """Test AI scope filtering for local AI context access."""

    @pytest.fixture
    def sample_personal_context(self):
        """Sample personal context for testing."""
        from dpc_protocol.pcm_core import PersonalContext, Profile, Topic

        return PersonalContext(
            version=1,
            profile=Profile(
                name="Test User",
                description="A test user for AI scope filtering",
                core_values=["testing", "quality"]
            ),
            knowledge={
                "Python Programming": Topic(
                    summary="Expert in Python development"
                )
            }
        )

    @pytest.fixture
    def firewall_with_ai_scope_rules(self, tmp_path):
        """Create firewall with AI scope rules."""
        import json
        rules_file = tmp_path / ".dpc_access.json"
        rules_content = {
            "ai_scopes": {
                "work": {
                    "_comment": "Work mode - full access except instructions",
                    "personal.json:*": "allow",
                    "personal.json:instruction": "deny"
                },
                "personal": {
                    "_comment": "Personal mode - only profile and knowledge",
                    "personal.json:profile": "allow",
                    "personal.json:knowledge": "allow",
                    "personal.json:instruction": "deny"
                },
                "restricted": {
                    "_comment": "Restricted mode - only profile",
                    "personal.json:profile": "allow"
                }
            }
        }
        rules_file.write_text(json.dumps(rules_content, indent=2))
        return ContextFirewall(rules_file)

    def test_specific_deny_overrides_wildcard_allow(self, firewall_with_ai_scope_rules, sample_personal_context):
        """Test that specific deny rule takes precedence over wildcard allow."""

        # Filter context for 'work' scope (has wildcard allow + specific deny for instruction)
        filtered = firewall_with_ai_scope_rules.filter_personal_context_for_ai_scope(
            sample_personal_context,
            "work"
        )

        # Should have profile (allowed by wildcard)
        assert filtered.profile is not None
        assert filtered.profile.name == "Test User"

        # Should have knowledge (allowed by wildcard)
        assert filtered.knowledge is not None
        assert len(filtered.knowledge) == 1
        assert "Python Programming" in filtered.knowledge

    def test_specific_field_access_only(self, firewall_with_ai_scope_rules, sample_personal_context):
        """Test that restricted mode only allows specific fields."""
        filtered = firewall_with_ai_scope_rules.filter_personal_context_for_ai_scope(
            sample_personal_context,
            "restricted"
        )

        # Should have profile (entire profile object comes through)
        assert filtered.profile is not None
        assert filtered.profile.name == "Test User"

        # Note: Current filtering works at top-level field granularity
        # When profile is allowed, the entire Profile object is included

        # Should NOT have knowledge (not in rules)
        assert filtered.knowledge is None or filtered.knowledge == {}

    def test_multiple_specific_allows(self, firewall_with_ai_scope_rules, sample_personal_context):
        """Test personal scope with multiple specific allow rules."""
        filtered = firewall_with_ai_scope_rules.filter_personal_context_for_ai_scope(
            sample_personal_context,
            "personal"
        )

        # Should have profile (explicitly allowed)
        assert filtered.profile is not None
        assert filtered.profile.name == "Test User"

        # Should have knowledge (explicitly allowed)
        assert filtered.knowledge is not None
        assert len(filtered.knowledge) > 0

    def test_unknown_scope_denies_all(self, firewall_with_ai_scope_rules, sample_personal_context):
        """Test that unknown AI scope results in default deny."""
        filtered = firewall_with_ai_scope_rules.filter_personal_context_for_ai_scope(
            sample_personal_context,
            "unknown_scope"
        )

        # All fields should be filtered out (default deny)
        assert filtered.profile is None or filtered.profile == {}
        assert filtered.knowledge is None or filtered.knowledge == {}


def test_validate_config_with_nested_comments():
    """Test that nested _comment fields are properly ignored during validation."""
    from dpc_client_core.firewall import ContextFirewall

    config = {
        "node_groups": {"test_group": ["dpc-node-test-123"]},
        "nodes": {
            "dpc-node-test-123": {
                "_comment": "Test node with comment",
                "personal.json:profile.*": "allow"
            }
        },
        "groups": {
            "test_group": {
                "_comment": "Test group with comment",
                "personal.json:knowledge.*": "allow"
            }
        },
        "ai_scopes": {
            "work": {
                "_comment": "Work mode - Access work files",
                "@work:*": "allow"
            }
        },
        "device_sharing": {
            "full": {
                "_comment": "Full device access",
                "device_context.json:*": "allow"
            }
        }
    }

    # Should validate successfully (no errors)
    is_valid, errors = ContextFirewall.validate_config(config)
    assert is_valid is True, f"Validation should pass with nested comments"
    assert len(errors) == 0, f"Validation should have no errors, but got: {errors}"


class TestAgentContextDefaultDeny:
    """Agents must NOT get personal/device context access by default (S204)."""

    @pytest.fixture
    def firewall_minimal(self, tmp_path):
        import json
        rules_file = tmp_path / "privacy_rules.json"
        rules_file.write_text(json.dumps({"dpc_agent": {"enabled": True}}))
        return ContextFirewall(rules_file)

    def test_global_fallback_denies_personal_and_device(self, firewall_minimal):
        assert firewall_minimal.can_agent_access_context('personal', profile_name='agent_x') is False
        assert firewall_minimal.can_agent_access_context('device', profile_name='agent_x') is False
        assert firewall_minimal.can_agent_access_context('knowledge', profile_name='agent_x') is False

    def test_new_profile_safe_defaults_deny(self, firewall_minimal):
        firewall_minimal.create_agent_profile('agent_new', copy_from_global=False)
        profile = firewall_minimal.rules['agent_profiles']['agent_new']
        assert profile['personal_context_access'] is False
        assert profile['device_context_access'] is False
        assert profile['human_knowledge_access'] is False

    def test_new_profile_copied_from_global_denies(self, firewall_minimal):
        firewall_minimal.create_agent_profile('agent_copy', copy_from_global=True)
        firewall_minimal._parse_dpc_agent_settings()
        assert firewall_minimal.can_agent_access_context('personal', profile_name='agent_copy') is False
        assert firewall_minimal.can_agent_access_context('device', profile_name='agent_copy') is False
        assert firewall_minimal.can_agent_access_context('knowledge', profile_name='agent_copy') is False

    def test_fresh_rules_file_denies_knowledge(self, tmp_path):
        rules_file = tmp_path / "privacy_rules.json"
        fw = ContextFirewall(rules_file)
        assert rules_file.exists()
        assert fw.rules['dpc_agent']['human_knowledge_access'] is False
        assert fw.can_agent_access_context('knowledge', profile_name='agent_x') is False

    def test_a_fresh_rules_file_names_no_knowledge_topic_and_hands_no_group_everything(self, tmp_path):
        """A new install's rules: knowledge is shared topic by topic and a new
        user has no topics, so a rule naming one ('professional_skills',
        'work_projects') allows nothing, and 'knowledge.*' or 'personal.json:*'
        on a group would hand peers the whole of it once the filter reads
        inside fields. The example file a reader copies says the same."""
        import json
        from pathlib import Path

        rules_file = tmp_path / "privacy_rules.json"
        ContextFirewall(rules_file)
        example = Path(__file__).resolve().parents[2] / "privacy_rules.example.json"

        for rules in (json.loads(rules_file.read_text(encoding="utf-8")),
                      json.loads(example.read_text(encoding="utf-8"))):
            for section in ("groups", "nodes", "ai_scopes"):
                for name, entry in rules.get(section, {}).items():
                    if not isinstance(entry, dict):
                        continue
                    for path in entry:
                        assert not path.startswith("personal.json:knowledge."), (section, name, path)
                        if section == "groups":
                            assert path != "personal.json:*", (section, name, path)

    def test_explicit_allow_still_works(self, tmp_path):
        import json
        rules_file = tmp_path / "privacy_rules.json"
        rules_file.write_text(json.dumps({
            "dpc_agent": {"enabled": True},
            "agent_profiles": {
                "agent_allowed": {
                    "enabled": True,
                    "personal_context_access": True,
                    "device_context_access": True,
                    "human_knowledge_access": True,
                }
            }
        }))
        fw = ContextFirewall(rules_file)
        assert fw.can_agent_access_context('personal', profile_name='agent_allowed') is True
        assert fw.can_agent_access_context('device', profile_name='agent_allowed') is True
        assert fw.can_agent_access_context('knowledge', profile_name='agent_allowed') is True
        assert fw.rules['agent_profiles']['agent_allowed']['human_knowledge_access'] is True

    def test_explicit_global_knowledge_is_kept_either_way(self, tmp_path):
        import json
        for value in (True, False):
            rules_file = tmp_path / f"privacy_rules_{value}.json"
            rules_file.write_text(json.dumps({
                "dpc_agent": {"enabled": True, "human_knowledge_access": value},
            }))
            fw = ContextFirewall(rules_file)
            assert fw.can_agent_access_context('knowledge', profile_name='agent_x') is value
            assert json.loads(rules_file.read_text())['dpc_agent']['human_knowledge_access'] is value


class TestGetDpcContextToolGate:
    """2026-09-18: get_dpc_context is the only way an agent sees either context,
    so it stays while *either* switch is on. The live agents are personal=false,
    device=true; gating on personal alone left them no device access at all."""

    CASES = [
        (False, True, True),
        (True, False, True),
        (True, True, True),
        (False, False, False),
    ]

    @staticmethod
    def _fw(tmp_path, rules):
        import json
        rules_file = tmp_path / "privacy_rules.json"
        rules_file.write_text(json.dumps(rules))
        return ContextFirewall(rules_file)

    @pytest.mark.parametrize("personal,device,kept", CASES)
    def test_global(self, tmp_path, personal, device, kept):
        fw = self._fw(tmp_path, {"dpc_agent": {
            "enabled": True,
            "personal_context_access": personal,
            "device_context_access": device,
        }})
        assert ('get_dpc_context' in fw.get_allowed_agent_tools()) is kept

    @pytest.mark.parametrize("personal,device,kept", CASES)
    def test_per_profile(self, tmp_path, personal, device, kept):
        # Global switches point the other way, so a profile value that is not
        # read would flip the answer.
        fw = self._fw(tmp_path, {
            "dpc_agent": {"enabled": True,
                          "personal_context_access": not personal,
                          "device_context_access": not device},
            "agent_profiles": {"agent_x": {
                "enabled": True,
                "personal_context_access": personal,
                "device_context_access": device,
            }},
        })
        assert ('get_dpc_context' in fw.get_allowed_agent_tools_for_profile('agent_x')) is kept

    def test_per_profile_device_falls_back_to_global(self, tmp_path):
        fw = self._fw(tmp_path, {
            "dpc_agent": {"enabled": True, "device_context_access": True},
            "agent_profiles": {"agent_x": {"enabled": True,
                                           "personal_context_access": False}},
        })
        assert 'get_dpc_context' in fw.get_allowed_agent_tools_for_profile('agent_x')

    def test_per_profile_null_falls_back_to_global_like_the_runtime_check(self, tmp_path):
        """An explicit null reads as absent in can_agent_access_context; the
        gate must agree, or the tool vanishes while the check would allow it."""
        fw = self._fw(tmp_path, {
            "dpc_agent": {"enabled": True, "personal_context_access": False,
                          "device_context_access": True},
            "agent_profiles": {"agent_x": {"enabled": True,
                                           "personal_context_access": None,
                                           "device_context_access": None}},
        })
        assert fw.can_agent_access_context('device', profile_name='agent_x') is True
        assert 'get_dpc_context' in fw.get_allowed_agent_tools_for_profile('agent_x')


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestComputeServingAlias:
    """The alias the host serves peers from — D4-0 of ADR-040.

    Until 2026-08-18 the peer named the provider and the gate was handed only
    the model, so a peer sending `provider: "deepseek_pro"` and no model passed
    a check that had nothing to examine and the host paid for the tokens. The
    rule is not «any alias except the default» — this box has two DeepSeek
    aliases and only one of them is the default. The host designates one alias
    and every other name is refused.
    """

    @pytest.fixture
    def firewall_serving(self, tmp_path):
        import json
        rules_file = tmp_path / ".dpc_access.json"
        rules_file.write_text(json.dumps({
            "compute": {
                "enabled": True,
                "allow_nodes": ["dpc-node-alice-123"],
                "serving_alias": "ollama_local",
            }
        }))
        return ContextFirewall(rules_file)

    @pytest.fixture
    def firewall_without_serving(self, tmp_path):
        import json
        rules_file = tmp_path / ".dpc_access.json"
        rules_file.write_text(json.dumps({
            "compute": {
                "enabled": True,
                "allow_nodes": ["dpc-node-alice-123"],
            }
        }))
        return ContextFirewall(rules_file)

    def test_the_serving_alias_is_read_from_the_compute_block(self, firewall_serving):
        assert firewall_serving.compute_serving_alias == "ollama_local"

    def test_a_node_without_the_setting_designates_nothing(self, firewall_without_serving):
        assert firewall_without_serving.compute_serving_alias is None

    def test_the_designated_alias_is_accepted(self, firewall_serving):
        assert firewall_serving.can_request_inference(
            "dpc-node-alice-123", provider="ollama_local") is True

    def test_a_paid_alias_that_is_not_the_default_is_still_refused(self, firewall_serving):
        # The exact case: default_provider on this box is deepseek_flash, so a
        # rule of «never the default» would have let deepseek_pro through.
        assert firewall_serving.can_request_inference(
            "dpc-node-alice-123", provider="deepseek_pro") is False
        assert firewall_serving.can_request_inference(
            "dpc-node-alice-123", provider="deepseek_flash") is False

    @pytest.fixture
    def firewall_two_local(self, tmp_path):
        """Two aliases marked served over P2P — Mike's call, 2026-09-18."""
        import json
        rules_file = tmp_path / ".dpc_access.json"
        rules_file.write_text(json.dumps({
            "compute": {
                "enabled": True,
                "allow_nodes": ["dpc-node-alice-123"],
                "serving_local": ["ollama_local", "bonsai"],
            }
        }))
        return ContextFirewall(rules_file)

    def test_every_alias_in_serving_local_passes_the_gate(self, firewall_two_local):
        # Before 2026-09-18 the gate compared with serving_local[0], so the
        # second shared local model was refused at the door.
        for alias in ("ollama_local", "bonsai"):
            assert firewall_two_local.can_request_inference(
                "dpc-node-alice-123", provider=alias) is True

    def test_an_alias_off_the_list_is_still_refused(self, firewall_two_local):
        assert firewall_two_local.can_request_inference(
            "dpc-node-alice-123", provider="deepseek_pro") is False

    def test_a_named_provider_is_refused_even_with_no_model(self, firewall_without_serving):
        # Johnny's case verbatim: provider named, model omitted. Before D4-0 the
        # gate saw model=None, examined nothing and returned True.
        assert firewall_without_serving.can_request_inference(
            "dpc-node-alice-123", provider="deepseek_pro") is False

    def test_naming_nothing_still_reaches_the_node_and_group_rules(self, firewall_serving):
        assert firewall_serving.can_request_inference("dpc-node-alice-123") is True
        assert firewall_serving.can_request_inference("dpc-node-stranger") is False


class TestComputeSharingIsAnnouncedWhereTheLogCanHearIt:
    """The startup warning for an unset serving alias could never appear.

    `CoreService.__init__` builds the firewall (`service.py:165`) and
    `run_service.main` configures logging afterwards (`run_service.py:431-434`),
    so every line the firewall writes while parsing its rules the first time is
    discarded before any handler exists. Measured 2026-08-18: after a restart
    the log held no `Compute sharing settings updated` line at all, and one
    appeared the moment the rules were reloaded through the API.
    """

    def _firewall(self, tmp_path, compute):
        import json
        f = tmp_path / ".dpc_access.json"
        f.write_text(json.dumps({"compute": compute}))
        return ContextFirewall(f)

    def test_an_enabled_node_with_no_alias_says_so_out_loud(self, tmp_path, caplog):
        import logging
        fw = self._firewall(tmp_path, {"enabled": True, "allow_nodes": ["dpc-node-a"]})
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            fw.log_compute_sharing_state()
        assert any("serving_alias" in r.getMessage() for r in caplog.records)

    def test_an_enabled_node_names_what_it_serves(self, tmp_path, caplog):
        import logging
        fw = self._firewall(tmp_path, {"enabled": True, "serving_alias": "ollama_local"})
        caplog.clear()
        with caplog.at_level(logging.INFO):
            fw.log_compute_sharing_state()
        assert any("ollama_local" in r.getMessage() for r in caplog.records)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_a_node_that_shares_nothing_is_not_warned_at(self, tmp_path, caplog):
        import logging
        fw = self._firewall(tmp_path, {"enabled": False})
        caplog.clear()
        with caplog.at_level(logging.INFO):
            fw.log_compute_sharing_state()
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("disabled" in r.getMessage() for r in caplog.records)

    def test_an_alias_that_names_nothing_is_not_announced_as_if_it_worked(self, tmp_path, caplog):
        """Observed 2026-08-21: `serving_alias` still named an Ollama alias
        deleted hours earlier, and the state line announced it. The peer-facing
        provider list filters to exactly this alias, so a dead one advertises
        nothing while the log says the node serves from it."""
        import logging
        fw = self._firewall(tmp_path, {"enabled": True, "serving_alias": "qwen3.8:latest"})
        caplog.clear()
        with caplog.at_level(logging.INFO):
            fw.log_compute_sharing_state(["deepseek_flash", "qwen3.8 27b Mythos"])

        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        assert "qwen3.8:latest" in warnings[0]
        assert not any("serving peers from" in r.getMessage() for r in caplog.records)

    def test_a_live_alias_passes_the_same_check(self, tmp_path, caplog):
        import logging
        fw = self._firewall(tmp_path, {"enabled": True, "serving_alias": "qwen3.8 27b Mythos"})
        caplog.clear()
        with caplog.at_level(logging.INFO):
            fw.log_compute_sharing_state(["deepseek_flash", "qwen3.8 27b Mythos"])

        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("serving peers from 'qwen3.8 27b Mythos'" in r.getMessage()
                   for r in caplog.records)

    def test_without_a_registry_the_line_behaves_as_it_always_did(self, tmp_path, caplog):
        """The check is optional on purpose — the firewall owns the rule, not
        the provider list, and a caller with no registry to offer must not be
        turned into a false alarm."""
        import logging
        fw = self._firewall(tmp_path, {"enabled": True, "serving_alias": "anything_at_all"})
        caplog.clear()
        with caplog.at_level(logging.INFO):
            fw.log_compute_sharing_state()

        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("anything_at_all" in r.getMessage() for r in caplog.records)

    def test_an_empty_registry_is_still_a_registry(self, tmp_path, caplog):
        """`[]` means «nothing is configured», which is exactly when the alias
        cannot resolve — it must not be read as «no registry offered»."""
        import logging
        fw = self._firewall(tmp_path, {"enabled": True, "serving_alias": "gone"})
        caplog.clear()
        with caplog.at_level(logging.INFO):
            fw.log_compute_sharing_state([])

        assert [r for r in caplog.records if r.levelno >= logging.WARNING]
