"""The reconciler ("Argo CD mode", 17-reconciler.md, milestone M6).

M6.1 (docs/plan/m6-reconciler.md): queue and scheduler interfaces with their
SQLite / in-memory implementation and a fake clock (``queue``, ``clock``),
triggers and their folding (``triggers``), enrollment and status records in
the store (``records``), the git source (``source``), one iteration R1–R8
without policy (``iteration``) and the ``bdz reconcile`` commands
(``commands``).

Submodules are imported by their users: ``bdz --help`` stays fast."""
