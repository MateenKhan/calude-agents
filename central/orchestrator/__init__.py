"""Orchestrator package — autonomous multi-agent fleet supervisor.

Sits ON TOP of the agent-manager skill (imports tmux_helper / agent_config /
runtime_state) without modifying them. Stdlib-only.

Subsystems (built in order):
  worktree  — one git worktree per agent (isolation)
  signals   — structured agent<->orchestrator signalling
  resources — resource governor (load/mem aware pause/resume via SIGSTOP/SIGCONT)
  gate      — verification gate (independent re-check of "completed" work)
  core      — the supervisor loop tying it together
"""
