import pytest

from core.log_digest import build_log_digest, normalize_template


class Entry:
    def __init__(self, message, priority=6, unit="systemd", timestamp="2026-12-20T12:00:00"):
        self.message = message
        self.priority = priority
        self.unit = unit
        self.timestamp = timestamp


def _unique_letter(index: int) -> str:
    letters = "abcdefghijklmnopqrstuvwxyz"
    return letters[index % 26] + letters[(index // 26) % 26] + letters[(index // 676) % 26]


def test_template_normalization_strips_variable_fields():
    a = normalize_template("pcieport 0000:00:1c.0: PCIe Bus Error id=1234 at 192.168.1.20")
    b = normalize_template("pcieport 0000:00:1c.1: PCIe Bus Error id=9876 at 192.168.1.21")
    assert a == b
    assert "192.168.1.20" not in a and "<ip>" in a


def test_digest_collapses_flood_into_one_template():
    entries = [
        Entry(
            f"pcieport 0000:00:1c.0: PCIe Bus Error: severity=Corrected, id={i}",
            priority=3,
            unit="kernel",
        )
        for i in range(500)
    ]
    digest = build_log_digest(entries, max_chars=12000)
    assert digest.total_entries == 500
    assert digest.total_groups == 1
    assert digest.alert_entries == 500
    assert digest.needs_llm is True
    assert "[x500]" in digest.text
    assert len(digest.text) < 500


def test_routine_logs_do_not_need_llm():
    entries = [
        Entry("run-parts /etc/cron.hourly", unit="CRON"),
        Entry("sshd[123]: Accepted publickey for root from 192.168.1.198", unit="sshd"),
        Entry("Started nginx.service - A high performance web server", unit="systemd"),
        Entry("Reached target multi-user.target", unit="systemd"),
        Entry("pve-cluster[1234]: 数据验证成功", unit="pve-cluster"),
    ]
    digest = build_log_digest(entries, max_chars=12000)
    assert digest.needs_llm is False
    assert digest.alert_entries == 0
    assert digest.unknown_entries == 0
    assert digest.routine_entries == 5
    assert "常规日志已折叠" in digest.text


def test_unknown_info_escalates_and_mixed_routine_is_folded():
    entries = [
        Entry("run-parts /etc/cron.hourly", unit="CRON"),
        Entry("Started nginx.service", unit="systemd"),
        Entry("mystery daemon: something happened", unit="mystery", priority=6),
    ]
    digest = build_log_digest(entries, max_chars=12000)
    assert digest.needs_llm is True
    assert digest.unknown_entries == 1
    assert "mystery daemon: something happened" in digest.text
    assert "常规日志已折叠：2 条" in digest.text


def test_always_benign_override_folds_known_noise_even_at_low_priority():
    entries = [
        Entry('AVC apparmor="STATUS" operation="profile_load" name="foo"', priority=0, unit=""),
        Entry("auth key pair too old, rotating..", priority=4, unit="pvestatd.service"),
        Entry("EXT4-fs (dm-31): write access unavailable, skipping orphan cleanup", priority=3, unit=""),
        Entry("hrtimer: interrupt took 10180 ns", priority=4, unit=""),
    ]
    digest = build_log_digest(entries, max_chars=12000)
    assert digest.needs_llm is False
    assert digest.alert_entries == 0
    assert digest.routine_entries == 4


def test_real_alerts_are_not_swallowed_by_noise_patterns():
    entries = [
        Entry('AVC apparmor="DENIED" operation="open" name="/etc/shadow"', priority=0, unit=""),
        Entry("EXT4-fs (dm-31): write access unavailable, cannot proceed", priority=3, unit=""),
    ]
    digest = build_log_digest(entries, max_chars=12000)
    assert digest.needs_llm is True
    assert digest.alert_entries == 2
    assert digest.min_priority == 0


def test_warning_always_escalates():
    digest = build_log_digest([Entry("Starting nginx.service", priority=4)], max_chars=12000)
    assert digest.needs_llm is True
    assert digest.alert_entries == 1


def test_digest_is_strictly_capped_and_marks_truncation():
    entries = [
        Entry(f"mystery event {_unique_letter(i)}", unit=f"svc-{i}", priority=6)
        for i in range(300)
    ]
    digest = build_log_digest(entries, max_chars=1500)
    assert digest.needs_llm is True
    assert len(digest.text) <= 1500
    assert digest.truncated is True
    assert "省略" in digest.text


def test_frequency_threshold_escalates_routine_only_when_configured():
    entries = [Entry("run-parts /etc/cron.hourly", unit="CRON") for _ in range(250)]

    normal = build_log_digest(entries, max_chars=12000, frequency_threshold=200)
    assert normal.frequency_groups == 1
    assert normal.needs_llm is True
    assert "[高频常规]" in normal.text

    disabled = build_log_digest(entries, max_chars=12000, frequency_threshold=0)
    assert disabled.frequency_groups == 0
    assert disabled.needs_llm is False

    high = build_log_digest(entries, max_chars=12000, frequency_threshold=1000)
    assert high.needs_llm is False


def test_digest_ordering_alert_then_unknown_then_routine():
    entries = [
        Entry("run-parts /etc/cron.hourly", unit="CRON"),
        Entry("mystery event", unit="mystery", priority=6),
        Entry("disk I/O error", unit="kernel", priority=3),
    ]
    digest = build_log_digest(entries, max_chars=12000)
    alert_pos = digest.text.index("disk I/O error")
    unknown_pos = digest.text.index("mystery event")
    routine_pos = digest.text.index("常规日志已折叠")
    assert alert_pos < unknown_pos < routine_pos


def test_analyzer_truncates_oversized_logs():
    pytest.importorskip("langgraph")
    from core.analyzer import initialize_analysis

    out = initialize_analysis({
        "logs": "x" * 50000,
        "node_id": "node-1",
        "agent_url": "http://agent:8080",
    })
    content = out["messages"][0]["content"]
    assert "TRUNCATED" in content
    assert len(content) < 50000
