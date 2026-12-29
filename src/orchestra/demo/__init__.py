"""The demo task: a deterministic, verifiable audit.

The point of the demo is not the audit itself - it is that the work can be *checked*
by someone who did not do it. Detection is deterministic (an AST scan), the model
only classifies and explains, and the verifier recomputes the ground truth.
"""

from .audit import RULES, Finding, scan_source, verify_findings  # noqa: F401
