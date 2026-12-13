//! Whether the Linux webview (WebKitGTK) renders on the CPU.
//!
//! On a machine whose screen is driven by an integrated Intel GPU while an
//! NVIDIA GPU is present (the owner keeps the NVIDIA card for models), and on
//! Intel GPUs old enough for Mesa's `crocus` driver or older, WebKitWebProcess
//! aborted on GPU compositing (DPC Project #406, #407). Before the webview is
//! created, `apply` reads which adapter drives the display from the device
//! context (`hardware.display` in `<DPC home>/device_context.json`), or from
//! `/sys/class/drm` when the device context lacks it, and sets
//! `WEBKIT_DISABLE_COMPOSITING_MODE=1` (and `WEBKIT_DISABLE_DMABUF_RENDERER=1`)
//! when the hardware calls for it. A value the person set is never touched;
//! Windows and macOS are never touched.
//!
//! `decide` and `env_to_set` are pure; the file reads stay at the edge.

#![cfg_attr(not(target_os = "linux"), allow(dead_code))]

use std::path::{Path, PathBuf};

use serde_json::Value;

pub const COMPOSITING_VAR: &str = "WEBKIT_DISABLE_COMPOSITING_MODE";
pub const DMABUF_VAR: &str = "WEBKIT_DISABLE_DMABUF_RENDERER";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Vendor {
    Intel,
    Amd,
    Nvidia,
    Other,
}

/// One DRM card as the device context or `/sys/class/drm` describes it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DisplayCard {
    pub vendor: Vendor,
    pub pci_device_id: Option<u16>,
    pub drives_display: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DisplayFacts {
    pub cards: Vec<DisplayCard>,
    /// An NVIDIA GPU known from outside the DRM cards: nvidia-smi answered
    /// (`nvidia_display_active`), or the `nvidia` kernel module is loaded.
    pub nvidia_outside_drm: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Decision {
    /// Windows or macOS: nothing is decided, nothing is set.
    NotLinux,
    /// The person set `WEBKIT_DISABLE_COMPOSITING_MODE`; kept as it is.
    SetByPerson(String),
    /// No adapter driving the display was found.
    Unknown,
    /// Nothing calls for the CPU; GPU rendering stays.
    Gpu,
    /// The display is on an Intel GPU while an NVIDIA GPU is present.
    CpuIntelBesideNvidia,
    /// The display is on an Intel GPU of generation 7.5 or older (its PCI device id).
    CpuOldIntel(u16),
}

/// The decision, from facts already read. `is_linux` is the build target,
/// `set_by_person` the value of `WEBKIT_DISABLE_COMPOSITING_MODE` if set.
pub fn decide(is_linux: bool, set_by_person: Option<&str>, facts: Option<&DisplayFacts>) -> Decision {
    if !is_linux {
        return Decision::NotLinux;
    }
    if let Some(value) = set_by_person {
        return Decision::SetByPerson(value.to_string());
    }
    let Some(facts) = facts else {
        return Decision::Unknown;
    };
    if !facts.cards.iter().any(|c| c.drives_display) {
        return Decision::Unknown;
    }
    let intel_on_screen: Vec<&DisplayCard> = facts
        .cards
        .iter()
        .filter(|c| c.drives_display && c.vendor == Vendor::Intel)
        .collect();
    if intel_on_screen.is_empty() {
        return Decision::Gpu;
    }
    let nvidia_present =
        facts.nvidia_outside_drm || facts.cards.iter().any(|c| c.vendor == Vendor::Nvidia);
    if nvidia_present {
        return Decision::CpuIntelBesideNvidia;
    }
    if let Some(id) = intel_on_screen
        .iter()
        .filter_map(|c| c.pci_device_id)
        .find(|id| is_crocus_era_intel(*id))
    {
        return Decision::CpuOldIntel(id);
    }
    Decision::Gpu
}

/// The variables to set for a decision: both for a CPU decision, except a
/// `WEBKIT_DISABLE_DMABUF_RENDERER` the person set themselves; none otherwise.
pub fn env_to_set(decision: &Decision, dmabuf_set_by_person: bool) -> Vec<(&'static str, &'static str)> {
    match decision {
        Decision::CpuIntelBesideNvidia | Decision::CpuOldIntel(_) => {
            let mut vars = vec![(COMPOSITING_VAR, "1")];
            if !dmabuf_set_by_person {
                vars.push((DMABUF_VAR, "1"));
            }
            vars
        }
        _ => Vec::new(),
    }
}

/// The one line printed at start; None off Linux.
pub fn log_line(decision: &Decision, set: &[(&str, &str)], source: &str) -> Option<String> {
    let vars = set.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join(", ");
    match decision {
        Decision::NotLinux => None,
        Decision::SetByPerson(value) => Some(format!(
            "DPC UI leaves webview rendering as set: {COMPOSITING_VAR}={value}"
        )),
        Decision::Unknown => Some(format!(
            "DPC UI keeps GPU rendering: no adapter driving the display was found ({source})"
        )),
        Decision::Gpu => Some(format!(
            "DPC UI keeps GPU rendering: the display is not on an Intel GPU beside an NVIDIA GPU, \
             nor on an Intel GPU of generation 7.5 or older ({source})"
        )),
        Decision::CpuIntelBesideNvidia => Some(format!(
            "DPC UI renders on the CPU: the display is on an integrated Intel GPU while an NVIDIA \
             GPU is present ({vars}; {source})"
        )),
        Decision::CpuOldIntel(id) => Some(format!(
            "DPC UI renders on the CPU: the display is on an Intel GPU of generation 7.5 or older \
             (PCI device {id:#06x}), which Mesa drives with crocus or older ({vars}; {source})"
        )),
    }
}

/// Intel GPUs of generation 7.5 (Haswell) and older: Mesa drives gen 4 to 7.5
/// with `crocus` and gen 2 to 3 with `i915`; gen 8 (Broadwell) and newer are on
/// `iris`. The ids are the kernel's `include/drm/intel/pciids.h` from i830 to
/// Valleyview (the last family before Broadwell): every id there, 108 of them.
pub fn is_crocus_era_intel(device_id: u16) -> bool {
    CROCUS_ERA_INTEL_IDS.contains(&device_id)
}

const CROCUS_ERA_INTEL_IDS: [u16; 108] = [
    // gen 2-3: i830, 845G, 85x, 865G, 915G, 915GM, 945G, 945GM
    0x3577, 0x2562, 0x3582, 0x358e, 0x2572, 0x2582, 0x258a, 0x2592, 0x2772, 0x27a2, 0x27ae,
    // gen 4: 965G, G33, 965GM, GM45, G45
    0x2972, 0x2982, 0x2992, 0x29a2, 0x29b2, 0x29c2, 0x29d2, 0x2a02, 0x2a12, 0x2a42, 0x2e02,
    0x2e12, 0x2e22, 0x2e32, 0x2e42, 0x2e92,
    // gen 3: Pineview
    0xa001, 0xa011,
    // gen 5: Ironlake
    0x0042, 0x0046,
    // gen 6: Sandy Bridge
    0x0102, 0x010a, 0x0112, 0x0122, 0x0106, 0x0116, 0x0126,
    // gen 7: Ivy Bridge
    0x0156, 0x0166, 0x0152, 0x015a, 0x0162, 0x016a,
    // gen 7.5: Haswell
    0x0a02, 0x0a06, 0x0a0a, 0x0a0b, 0x0a0e, 0x0402, 0x0406, 0x040a, 0x040b, 0x040e, 0x0c02,
    0x0c06, 0x0c0a, 0x0c0b, 0x0c0e, 0x0d02, 0x0d06, 0x0d0a, 0x0d0b, 0x0d0e, 0x0a12, 0x0a16,
    0x0a1a, 0x0a1b, 0x0a1e, 0x0412, 0x0416, 0x041a, 0x041b, 0x041e, 0x0c12, 0x0c16, 0x0c1a,
    0x0c1b, 0x0c1e, 0x0d12, 0x0d16, 0x0d1a, 0x0d1b, 0x0d1e, 0x0a22, 0x0a26, 0x0a2a, 0x0a2b,
    0x0a2e, 0x0422, 0x0426, 0x042a, 0x042b, 0x042e, 0x0c22, 0x0c26, 0x0c2a, 0x0c2b, 0x0c2e,
    0x0d22, 0x0d26, 0x0d2a, 0x0d2b, 0x0d2e,
    // gen 7: Valleyview (Bay Trail)
    0x0f30, 0x0f31, 0x0f32, 0x0f33,
];

/// "0x8086" (sysfs and the device context write it so) as a number.
pub fn parse_hex_id(text: &str) -> Option<u16> {
    let t = text.trim();
    let digits = t.strip_prefix("0x").or_else(|| t.strip_prefix("0X")).unwrap_or(t);
    u16::from_str_radix(digits, 16).ok()
}

/// The vendor from the PCI vendor id, else from the kernel driver's name.
pub fn vendor_of(pci_vendor_id: Option<u16>, driver: Option<&str>) -> Vendor {
    match pci_vendor_id {
        Some(0x8086) => return Vendor::Intel,
        Some(0x1002) => return Vendor::Amd,
        Some(0x10de) => return Vendor::Nvidia,
        Some(_) => return Vendor::Other,
        None => {}
    }
    match driver {
        Some("i915") | Some("xe") => Vendor::Intel,
        Some("amdgpu") | Some("radeon") => Vendor::Amd,
        Some("nvidia") | Some("nouveau") => Vendor::Nvidia,
        _ => Vendor::Other,
    }
}

/// `hardware.display` of a parsed device_context.json; None when it is absent
/// (a first run, an older backend) or not the expected shape.
pub fn facts_from_device_context(doc: &Value) -> Option<DisplayFacts> {
    let display = doc.get("hardware")?.get("display")?;
    let cards = display
        .get("cards")?
        .as_array()?
        .iter()
        .map(|c| {
            let text = |key: &str| c.get(key).and_then(Value::as_str);
            DisplayCard {
                vendor: vendor_of(text("pci_vendor_id").and_then(parse_hex_id), text("driver")),
                pci_device_id: text("pci_device_id").and_then(parse_hex_id),
                drives_display: c.get("drives_display").and_then(Value::as_bool).unwrap_or(false),
            }
        })
        .collect();
    let nvidia_outside_drm = display
        .get("nvidia_display_active")
        .and_then(Value::as_array)
        .is_some_and(|a| !a.is_empty());
    Some(DisplayFacts { cards, nvidia_outside_drm })
}

/// The driver named by a sysfs `uevent` file (`DRIVER=i915`).
pub fn driver_from_uevent(uevent: &str) -> Option<String> {
    uevent
        .lines()
        .find_map(|l| l.strip_prefix("DRIVER="))
        .map(|d| d.trim().to_string())
        .filter(|d| !d.is_empty())
}

fn read_trimmed(path: &Path) -> Option<String> {
    std::fs::read_to_string(path).ok().map(|s| s.trim().to_string())
}

fn card_number(name: &str) -> Option<u32> {
    name.strip_prefix("card")?.parse().ok()
}

/// The DRM cards under `drm_root` (`/sys/class/drm`), as the backend's
/// collector reads them; `nvidia_module` (`/sys/module/nvidia`) existing
/// counts as an NVIDIA GPU present. None when the tree cannot be listed.
pub fn facts_from_sysfs(drm_root: &Path, nvidia_module: &Path) -> Option<DisplayFacts> {
    let entries: Vec<String> = std::fs::read_dir(drm_root)
        .ok()?
        .filter_map(|e| e.ok())
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    let mut card_names: Vec<&String> =
        entries.iter().filter(|n| card_number(n).is_some()).collect();
    card_names.sort_by_key(|n| card_number(n));
    let cards = card_names
        .into_iter()
        .map(|name| {
            let prefix = format!("{name}-");
            let drives_display = entries.iter().filter(|e| e.starts_with(&prefix)).any(|c| {
                read_trimmed(&drm_root.join(c).join("status")).as_deref() == Some("connected")
            });
            let device = drm_root.join(name).join("device");
            let driver = std::fs::read_link(device.join("driver"))
                .ok()
                .and_then(|p| p.file_name().map(|f| f.to_string_lossy().into_owned()))
                .or_else(|| read_trimmed(&device.join("uevent")).and_then(|u| driver_from_uevent(&u)));
            DisplayCard {
                vendor: vendor_of(
                    read_trimmed(&device.join("vendor")).and_then(|v| parse_hex_id(&v)),
                    driver.as_deref(),
                ),
                pci_device_id: read_trimmed(&device.join("device")).and_then(|v| parse_hex_id(&v)),
                drives_display,
            }
        })
        .collect();
    Some(DisplayFacts { cards, nvidia_outside_drm: nvidia_module.exists() })
}

/// The DPC home as `dpc_protocol.paths.dpc_home` resolves it: `DPC_HOME` when
/// set and not blank (`~` and `~/` expanded, a relative path taken from the
/// working directory), else `<home>/.dpc`.
pub fn dpc_home_from(dpc_home_env: Option<&str>, home: Option<&Path>, cwd: Option<&Path>) -> Option<PathBuf> {
    if let Some(raw) = dpc_home_env.map(str::trim).filter(|s| !s.is_empty()) {
        let expanded = if raw == "~" {
            home?.to_path_buf()
        } else if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\")) {
            let mut p = home?.to_path_buf();
            p.extend(rest.split(['/', '\\']).filter(|s| !s.is_empty()));
            p
        } else {
            PathBuf::from(raw)
        };
        if expanded.is_absolute() {
            return Some(expanded);
        }
        return cwd.map(|c| c.join(expanded));
    }
    home.map(|h| h.join(".dpc"))
}

/// The facts and where they came from: the device context first, the sysfs
/// tree when the device context lacks them.
#[cfg(target_os = "linux")]
fn gather_facts() -> (Option<DisplayFacts>, &'static str) {
    let home = std::env::var_os("HOME").map(PathBuf::from);
    let cwd = std::env::current_dir().ok();
    let dpc_home_env = std::env::var("DPC_HOME").ok();
    let from_context = dpc_home_from(dpc_home_env.as_deref(), home.as_deref(), cwd.as_deref())
        .and_then(|h| std::fs::read_to_string(h.join("device_context.json")).ok())
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
        .and_then(|doc| facts_from_device_context(&doc));
    if let Some(facts) = from_context {
        return (Some(facts), "from device_context.json");
    }
    (
        facts_from_sysfs(Path::new("/sys/class/drm"), Path::new("/sys/module/nvidia")),
        "from /sys/class/drm",
    )
}

/// Decide and set the variables. Call first in `main`, before any thread and
/// before the webview exists. Does nothing off Linux.
pub fn apply() {
    #[cfg(target_os = "linux")]
    {
        let set_by_person =
            std::env::var_os(COMPOSITING_VAR).map(|v| v.to_string_lossy().into_owned());
        let (facts, source) = if set_by_person.is_none() {
            gather_facts()
        } else {
            (None, "")
        };
        let decision = decide(true, set_by_person.as_deref(), facts.as_ref());
        let set = env_to_set(&decision, std::env::var_os(DMABUF_VAR).is_some());
        for (key, value) in &set {
            std::env::set_var(key, value);
        }
        if let Some(line) = log_line(&decision, &set, source) {
            eprintln!("{line}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn card(vendor: Vendor, id: Option<u16>, drives_display: bool) -> DisplayCard {
        DisplayCard { vendor, pci_device_id: id, drives_display }
    }

    fn facts(cards: Vec<DisplayCard>, nvidia_outside_drm: bool) -> DisplayFacts {
        DisplayFacts { cards, nvidia_outside_drm }
    }

    /// Mike's node: HD 4000 (0x0162) on the screen, RTX 3060 without a display.
    fn mikes_node() -> DisplayFacts {
        facts(
            vec![card(Vendor::Intel, Some(0x0162), true), card(Vendor::Nvidia, Some(0x2504), false)],
            true,
        )
    }

    #[test]
    fn hybrid_intel_on_screen_beside_nvidia_renders_on_the_cpu() {
        assert_eq!(decide(true, None, Some(&mikes_node())), Decision::CpuIntelBesideNvidia);
    }

    #[test]
    fn hybrid_with_a_new_intel_still_renders_on_the_cpu() {
        // Alder Lake 0x4680 is on iris; the hybrid rule alone decides.
        let f = facts(vec![card(Vendor::Intel, Some(0x4680), true), card(Vendor::Nvidia, None, false)], false);
        assert_eq!(decide(true, None, Some(&f)), Decision::CpuIntelBesideNvidia);
    }

    #[test]
    fn nvidia_known_only_from_nvidia_smi_counts_as_present() {
        let f = facts(vec![card(Vendor::Intel, Some(0x4680), true)], true);
        assert_eq!(decide(true, None, Some(&f)), Decision::CpuIntelBesideNvidia);
    }

    #[test]
    fn nvidia_driving_the_display_keeps_the_gpu() {
        let f = facts(vec![card(Vendor::Intel, Some(0x4680), false), card(Vendor::Nvidia, Some(0x2504), true)], true);
        assert_eq!(decide(true, None, Some(&f)), Decision::Gpu);
        let only_nvidia = facts(vec![card(Vendor::Nvidia, Some(0x2504), true)], true);
        assert_eq!(decide(true, None, Some(&only_nvidia)), Decision::Gpu);
    }

    #[test]
    fn amd_only_keeps_the_gpu() {
        let f = facts(vec![card(Vendor::Amd, Some(0x73bf), true)], false);
        assert_eq!(decide(true, None, Some(&f)), Decision::Gpu);
    }

    #[test]
    fn an_old_intel_alone_renders_on_the_cpu() {
        let ivy = facts(vec![card(Vendor::Intel, Some(0x0162), true)], false);
        assert_eq!(decide(true, None, Some(&ivy)), Decision::CpuOldIntel(0x0162));
        let haswell = facts(vec![card(Vendor::Intel, Some(0x0d2e), true)], false);
        assert_eq!(decide(true, None, Some(&haswell)), Decision::CpuOldIntel(0x0d2e));
    }

    #[test]
    fn the_first_broadwell_and_other_new_intels_alone_keep_the_gpu() {
        for id in [0x1602u16, 0x1606, 0x22b0, 0x0a84, 0x4680, 0x9a49, 0x46a6] {
            let f = facts(vec![card(Vendor::Intel, Some(id), true)], false);
            assert_eq!(decide(true, None, Some(&f)), Decision::Gpu, "{id:#06x}");
        }
    }

    #[test]
    fn an_intel_with_no_device_id_and_no_nvidia_keeps_the_gpu() {
        let f = facts(vec![card(Vendor::Intel, None, true)], false);
        assert_eq!(decide(true, None, Some(&f)), Decision::Gpu);
    }

    #[test]
    fn an_old_intel_that_does_not_drive_the_display_keeps_the_gpu() {
        let f = facts(vec![card(Vendor::Intel, Some(0x0162), false), card(Vendor::Amd, None, true)], false);
        assert_eq!(decide(true, None, Some(&f)), Decision::Gpu);
    }

    #[test]
    fn the_person_set_zero_keeps_the_gpu_and_nothing_is_set() {
        let d = decide(true, Some("0"), Some(&mikes_node()));
        assert_eq!(d, Decision::SetByPerson("0".into()));
        assert!(env_to_set(&d, false).is_empty());
    }

    #[test]
    fn the_person_set_one_is_left_as_is() {
        let d = decide(true, Some("1"), Some(&facts(vec![card(Vendor::Amd, None, true)], false)));
        assert_eq!(d, Decision::SetByPerson("1".into()));
        assert!(env_to_set(&d, false).is_empty());
        let empty = decide(true, Some(""), Some(&mikes_node()));
        assert_eq!(empty, Decision::SetByPerson(String::new()));
    }

    #[test]
    fn off_linux_nothing_is_decided_or_set() {
        let d = decide(false, None, Some(&mikes_node()));
        assert_eq!(d, Decision::NotLinux);
        assert!(env_to_set(&d, false).is_empty());
        assert_eq!(log_line(&d, &[], "x"), None);
        assert_eq!(decide(false, Some("0"), None), Decision::NotLinux);
    }

    #[test]
    fn no_facts_or_nothing_on_screen_is_unknown() {
        assert_eq!(decide(true, None, None), Decision::Unknown);
        let dark = facts(vec![card(Vendor::Intel, Some(0x0162), false), card(Vendor::Nvidia, None, false)], true);
        assert_eq!(decide(true, None, Some(&dark)), Decision::Unknown);
    }

    #[test]
    fn a_cpu_decision_sets_both_variables_unless_the_person_set_dmabuf() {
        let d = Decision::CpuIntelBesideNvidia;
        assert_eq!(env_to_set(&d, false), vec![(COMPOSITING_VAR, "1"), (DMABUF_VAR, "1")]);
        assert_eq!(env_to_set(&Decision::CpuOldIntel(0x0162), true), vec![(COMPOSITING_VAR, "1")]);
        assert!(env_to_set(&Decision::Gpu, false).is_empty());
        assert!(env_to_set(&Decision::Unknown, false).is_empty());
    }

    #[test]
    fn the_log_line_says_what_and_why() {
        let d = Decision::CpuIntelBesideNvidia;
        let line = log_line(&d, &env_to_set(&d, false), "from device_context.json").unwrap();
        assert_eq!(
            line,
            "DPC UI renders on the CPU: the display is on an integrated Intel GPU while an NVIDIA GPU is present \
             (WEBKIT_DISABLE_COMPOSITING_MODE=1, WEBKIT_DISABLE_DMABUF_RENDERER=1; from device_context.json)"
        );
        let old = log_line(&Decision::CpuOldIntel(0x0162), &[(COMPOSITING_VAR, "1")], "from /sys/class/drm").unwrap();
        assert!(old.contains("PCI device 0x0162"), "{old}");
    }

    #[test]
    fn the_id_table_matches_the_kernel_count_and_has_no_duplicates() {
        let mut ids = CROCUS_ERA_INTEL_IDS.to_vec();
        ids.sort_unstable();
        ids.dedup();
        assert_eq!(ids.len(), 108);
    }

    #[test]
    fn hex_ids_parse_as_sysfs_writes_them() {
        assert_eq!(parse_hex_id("0x8086\n"), Some(0x8086));
        assert_eq!(parse_hex_id("0X10DE"), Some(0x10de));
        assert_eq!(parse_hex_id("1002"), Some(0x1002));
        assert_eq!(parse_hex_id(""), None);
        assert_eq!(parse_hex_id("0xzz"), None);
    }

    #[test]
    fn the_vendor_falls_back_to_the_driver_name() {
        assert_eq!(vendor_of(Some(0x8086), Some("nvidia")), Vendor::Intel);
        assert_eq!(vendor_of(None, Some("xe")), Vendor::Intel);
        assert_eq!(vendor_of(None, Some("nouveau")), Vendor::Nvidia);
        assert_eq!(vendor_of(None, Some("radeon")), Vendor::Amd);
        assert_eq!(vendor_of(Some(0x1a03), Some("ast")), Vendor::Other);
        assert_eq!(vendor_of(None, None), Vendor::Other);
    }

    #[test]
    fn the_device_context_field_is_read_as_the_collector_writes_it() {
        let doc: Value = serde_json::from_str(
            r#"{"hardware": {"gpu": {"type": "nvidia"}, "display": {
                "cards": [
                  {"card": "card0", "driver": "i915", "vendor": "intel", "pci_vendor_id": "0x8086",
                   "pci_device_id": "0x0162", "drives_display": true},
                  {"card": "card1", "driver": "nvidia", "vendor": "nvidia", "pci_vendor_id": "0x10de",
                   "pci_device_id": "0x2504", "drives_display": false}],
                "nvidia_display_active": [false]}}}"#,
        )
        .unwrap();
        assert_eq!(facts_from_device_context(&doc), Some(mikes_node()));
    }

    #[test]
    fn a_device_context_without_the_field_gives_no_facts() {
        let older: Value = serde_json::from_str(r#"{"hardware": {"gpu": {"type": "nvidia"}}}"#).unwrap();
        assert_eq!(facts_from_device_context(&older), None);
        assert_eq!(facts_from_device_context(&serde_json::json!({})), None);
        let no_smi: Value = serde_json::from_str(
            r#"{"hardware": {"display": {"cards": [{"pci_vendor_id": "0x1002", "drives_display": true}]}}}"#,
        )
        .unwrap();
        assert_eq!(facts_from_device_context(&no_smi), Some(facts(vec![card(Vendor::Amd, None, true)], false)));
        // A card that does not say it drives a display does not.
        let unsaid: Value = serde_json::from_str(
            r#"{"hardware": {"display": {"cards": [{"pci_vendor_id": "0x8086", "pci_device_id": "0x0162"}]}}}"#,
        )
        .unwrap();
        assert_eq!(
            facts_from_device_context(&unsaid),
            Some(facts(vec![card(Vendor::Intel, Some(0x0162), false)], false))
        );
    }

    #[test]
    fn the_uevent_names_the_driver() {
        assert_eq!(driver_from_uevent("PCI_CLASS=30000\nDRIVER=i915\n"), Some("i915".into()));
        assert_eq!(driver_from_uevent("DRIVER=\n"), None);
        assert_eq!(driver_from_uevent(""), None);
    }

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("dpc-webview-rendering-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn sys_card(root: &Path, name: &str, vendor: &str, device: &str, driver: &str, connectors: &[(&str, &str)]) {
        let dev = root.join(name).join("device");
        std::fs::create_dir_all(&dev).unwrap();
        std::fs::write(dev.join("vendor"), format!("{vendor}\n")).unwrap();
        std::fs::write(dev.join("device"), format!("{device}\n")).unwrap();
        std::fs::write(dev.join("uevent"), format!("DRIVER={driver}\n")).unwrap();
        for (conn, status) in connectors {
            let c = root.join(format!("{name}-{conn}"));
            std::fs::create_dir_all(&c).unwrap();
            std::fs::write(c.join("status"), format!("{status}\n")).unwrap();
        }
    }

    #[test]
    fn the_first_run_reads_the_sysfs_tree_itself() {
        let root = scratch("first-run");
        let drm = root.join("drm");
        sys_card(&drm, "card0", "0x8086", "0x0162", "i915", &[("HDMI-A-1", "connected")]);
        sys_card(&drm, "card1", "0x10de", "0x2504", "nvidia", &[("DP-1", "disconnected")]);
        sys_card(&drm, "card10", "0x1002", "0x73bf", "amdgpu", &[]);
        std::fs::create_dir_all(drm.join("renderD128")).unwrap();
        let no_module = root.join("module").join("nvidia");

        let f = facts_from_sysfs(&drm, &no_module).unwrap();
        assert_eq!(
            f,
            facts(
                vec![
                    card(Vendor::Intel, Some(0x0162), true),
                    card(Vendor::Nvidia, Some(0x2504), false),
                    card(Vendor::Amd, Some(0x73bf), false),
                ],
                false
            )
        );
        assert_eq!(decide(true, None, Some(&f)), Decision::CpuIntelBesideNvidia);

        std::fs::create_dir_all(&no_module).unwrap();
        assert!(facts_from_sysfs(&drm, &no_module).unwrap().nvidia_outside_drm);
        assert_eq!(facts_from_sysfs(&root.join("absent"), &no_module), None);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_dpc_home_resolves_as_the_backend_does() {
        let home = Path::new("/srv/h");
        let cwd = Path::new("/work");
        assert_eq!(dpc_home_from(None, Some(home), Some(cwd)), Some(home.join(".dpc")));
        assert_eq!(dpc_home_from(Some("   "), Some(home), Some(cwd)), Some(home.join(".dpc")));
        assert_eq!(dpc_home_from(Some("~"), Some(home), Some(cwd)), Some(home.to_path_buf()));
        assert_eq!(dpc_home_from(Some("~/alt/dpc"), Some(home), Some(cwd)), Some(home.join("alt").join("dpc")));
        assert_eq!(dpc_home_from(Some("rel"), Some(home), Some(cwd)), Some(cwd.join("rel")));
        let abs = std::env::temp_dir().join("dpc-alt");
        let abs_text = abs.to_string_lossy().into_owned();
        assert_eq!(dpc_home_from(Some(&format!(" {abs_text} ")), Some(home), Some(cwd)), Some(abs));
        assert_eq!(dpc_home_from(None, None, Some(cwd)), None);
    }
}
