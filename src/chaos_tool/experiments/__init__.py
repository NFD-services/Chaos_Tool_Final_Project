"""Experiments: run one chaos experiment against a live system and judge it.

This is the thin end-to-end slice (D25): one hard-coded experiment, stored as
data (``experiments/*.json``), that goes through the whole Execute -> Judge
path:

    find containers -> baseline (probe + Locust) -> inject fault ->
    fault run (probe + Locust) -> rollback (always) -> recovery probe -> judge

Modules:

* ``model``      - Experiment (the input) and the result data classes
* ``docker_ops`` - the only module that talks to Docker (``docker`` CLI, D27)
* ``inject``     - network block with guaranteed rollback (D26, D30)
* ``traffic``    - the probe requests and the Locust load (D28)
* ``judge``      - checks that compare baseline and fault runs (D29)
* ``runner``     - puts it all together
"""
