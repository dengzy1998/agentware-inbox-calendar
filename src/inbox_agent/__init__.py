"""Autonomous inbox + calendar agent (Agentware 2026, Track T1).

Day-1 skeleton: mock backends only, stdlib only. All sends are
approval-gated and execute only against the mock outbox — never a
real mailbox.
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
