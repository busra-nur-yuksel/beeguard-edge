"""BeeGuard cloud bridge (Stage 5): a SEPARATE process from the safety controller.

It reads what the controller writes locally (JSONL event log, status file),
maps it to the BeeGuard backend device API and delivers it through a durable,
bounded SQLite queue over HTTPS. It never sends commands to the controller and
the controller never waits for it: a network outage or a crashed bridge does
not affect local protection.
"""
