import re
from typing import Any, List


class LogFilter:
    # syslog priorities: 0=emerg, 1=alert, 2=crit, 3=err, 4=warning
    alert_priorities = {0, 1, 2, 3, 4}

    # 已知常规（info/notice 级别）日志模式。
    # 注意：这些模式只用于收敛「纯例行日志」的 LLM 触发，不用于高危告警；
    # 任何 priority <= 4 的日志都会无条件升级给 LLM（见 is_alert_entry）。
    BENIGN_PATTERNS = [
        # 历史已有模式
        re.compile(r"/etc/cron\.hourly", re.IGNORECASE),
        re.compile(r"sata_monitor\.sh", re.IGNORECASE),
        re.compile(r"pve-cluster.*(数据验证成功|successful data validation)", re.IGNORECASE),
        re.compile(r"data verification successful", re.IGNORECASE),
        # SSH / 登录会话
        re.compile(r"^(?:sshd\[\d+\]:\s*)?Accepted (publickey|password) for ", re.IGNORECASE),
        re.compile(
            r"^(?:sshd\[\d+\]:\s*)?(Session opened|Session closed|Disconnected from|Received disconnect from|"
            r"pam_unix\(sshd:session\): session (opened|closed))",
            re.IGNORECASE,
        ),
        re.compile(r"systemd-logind.*(New session|Removed session|Session \d+ logged out)", re.IGNORECASE),
        re.compile(r"^(New session \d+ of user|Removed session \d+\.|Session \d+ logged out)", re.IGNORECASE),
        re.compile(r"pam_unix\([^)]*\): session (opened|closed) for user", re.IGNORECASE),
        re.compile(r"pam_env\(sshd:session\): deprecated reading of user environment enabled", re.IGNORECASE),
        re.compile(r"sudo.*session (opened|closed) for user", re.IGNORECASE),
        re.compile(r"successful auth for user", re.IGNORECASE),
        # cron / 定时任务
        re.compile(r"CRON\[\d+\]: \(.*\) CMD ", re.IGNORECASE),
        re.compile(r"^(?:\(.*\) )?CMD \(", re.IGNORECASE),
        re.compile(r"^run-parts", re.IGNORECASE),
        # systemd 单元常规启停（注意不包含 Failed / Error 等失败态）
        re.compile(
            r"^(Starting|Started|Stopping|Stopped|Finished|Reached target|Listening on|"
            r"Created slice|Created symlink|Removed slice|Deactivated successfully|"
            r"Queued start job|Activating|Deactivating|Consumed [\d.]+[a-z]* CPU time)\b",
            re.IGNORECASE,
        ),
        re.compile(r"^[^\s:]+: (Deactivated successfully|Consumed .* CPU time)\.?$", re.IGNORECASE),
        re.compile(r"^Closed \S+", re.IGNORECASE),
        re.compile(r"^Startup finished in ", re.IGNORECASE),
        # PVE 日常任务 / 备份 / 监控
        re.compile(r"^INFO: (?:Starting|Finished) Backup of VM ", re.IGNORECASE),
        re.compile(r"^INFO: Backup job finished successfully", re.IGNORECASE),
        re.compile(r"^INFO: starting new backup job: ", re.IGNORECASE),
        re.compile(r"^skipping disabled matcher ", re.IGNORECASE),
        re.compile(r"^update new package list: ", re.IGNORECASE),
        re.compile(r"^cleanup removed \d+ task logs$", re.IGNORECASE),
        re.compile(r"^<root@pam> starting task UPID:", re.IGNORECASE),
        re.compile(r"^<root@pam> end task UPID:.* OK$", re.IGNORECASE),
        re.compile(r"^received terminate request ", re.IGNORECASE),
        re.compile(r"^worker exit$", re.IGNORECASE),
        re.compile(r"^read: Connection reset by peer$", re.IGNORECASE),
        re.compile(r"^Device: /dev/\S+ \[SAT\], SMART .*Temperature_Celsius changed from ", re.IGNORECASE),
        re.compile(r"^(No longer )?Monitoring (thin pool|snapshot|dm-)\b", re.IGNORECASE),
        re.compile(r"^EXT4-fs \((?:dm-\d+|loop\d+p?\d*)\): (mounted filesystem|unmounting filesystem)", re.IGNORECASE),
        re.compile(r"^/\S*: [\d.]+ [KMG]iB .* trimmed on /dev/", re.IGNORECASE),
        re.compile(r"^(start|stop|shutdown|suspend|resume|destroy) VM \d+: UPID:", re.IGNORECASE),
        re.compile(r"^VM \d+ started with PID \d+\.$", re.IGNORECASE),
        re.compile(r"^worker \d+ (started|finished)$", re.IGNORECASE),
        re.compile(r"^\(\*system\*[^)]*\) RELOAD ", re.IGNORECASE),
        re.compile(r"^(Selected source \S+|System clock TAI offset set to \d+ seconds)", re.IGNORECASE),
        # 网络/块设备/时钟等内核与守护进程常规事件
        re.compile(r"^\s*loop\d+: ", re.IGNORECASE),
        re.compile(r"^pcieport .* ACS workaround enabled", re.IGNORECASE),
        re.compile(r"^Selected source .* \(.*\)$", re.IGNORECASE),
        re.compile(r"^rsyslog\.service: Sent signal SIGHUP", re.IGNORECASE),
        re.compile(r'^\[origin software="rsyslogd"', re.IGNORECASE),
        re.compile(r"^(tap\d+i\d+|veth\w+|br-\w+): (entered|left) (promiscuous mode|allmulticast mode)", re.IGNORECASE),
        re.compile(r"^(vmbr\d+|br-\w+): port \d+\((tap\d+i\d+|veth\w+)\) entered (blocking|forwarding|disabled) state", re.IGNORECASE),
        re.compile(r"^(tap\d+i\d+|veth\w+) \(unregistering\): left", re.IGNORECASE),
        re.compile(r"^veth\w+: renamed from ", re.IGNORECASE),
    ]

    # 即使 priority <= 4 也明确属于常规噪声的日志（journald 会把这些审计/提示记为低优先级）
    ALWAYS_BENIGN_PATTERNS = [
        re.compile(r'^AVC apparmor="STATUS" operation="profile_(load|replace)"', re.IGNORECASE),
        re.compile(r"^auth key pair too old, rotating\.", re.IGNORECASE),
        re.compile(r"^hrtimer: interrupt took \d+ ns", re.IGNORECASE),
        # 备份快照以只读方式挂载 ext4 时的正常提示（真正不可挂载会报 cannot proceed）
        re.compile(r"^EXT4-fs \(dm-\d+\): write access unavailable, skipping orphan cleanup$", re.IGNORECASE),
    ]

    def __init__(self):
        self.alert_priorities = {0, 1, 2, 3, 4}
        self.benign_patterns = self.BENIGN_PATTERNS
        self.always_benign_patterns = self.ALWAYS_BENIGN_PATTERNS

    @staticmethod
    def priority_of(entry: Any) -> int:
        """读取日志 priority；缺失/非法时按 info(6) 处理。"""
        raw = getattr(entry, "priority", 6)
        try:
            return int(raw)
        except (TypeError, ValueError):
            # 兼容历史/测试数据中形如 "err" 的字符串标识
            mapping = {
                "emerg": 0, "alert": 1, "crit": 2, "err": 3, "error": 3,
                "warning": 4, "warn": 4, "notice": 5, "info": 6, "debug": 7,
            }
            return mapping.get(str(raw).strip().lower(), 6)

    def is_alert_priority(self, priority: int) -> bool:
        return priority in self.alert_priorities

    def is_alert_entry(self, entry: Any) -> bool:
        return self.is_alert_priority(self.priority_of(entry))

    def is_benign_message(self, message: str) -> bool:
        if not message:
            return False
        return any(pattern.search(message) for pattern in self.benign_patterns)

    def is_always_benign_message(self, message: str) -> bool:
        """即使 priority 较低（<=4）也可安全折叠的已知常规日志。"""
        if not message:
            return False
        return any(pattern.search(message) for pattern in self.always_benign_patterns)

    def is_routine_entry(self, entry: Any) -> bool:
        if self.is_alert_entry(entry):
            return False
        message = getattr(entry, "message", "")
        return self.is_benign_message(message)

    def is_all_routine(self, entries: List[Any]) -> bool:
        """
        Check if a batch of logs consists entirely of known routine operations.
        Returns True if ALL logs are non-alert and match a known benign pattern.
        """
        if not entries:
            return False
        return all(self.is_routine_entry(entry) for entry in entries)


log_filter = LogFilter()
