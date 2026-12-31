# Packs

A pack is code for paid features, kept outside the hub and the engine so a project can copy only the free base.

- `plus/`: History (`history_store.py`) and its Excel export (`xlsx.py`). The hub loads them when the folder is
  there. Without it the hub still starts, and History says it isn't available on that hub.

Which plan may use a feature is decided in `hub/plan.py`, not here.
