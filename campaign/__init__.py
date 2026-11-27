"""@package campaign
@brief Instance generator and campaign pipeline (Spec_generator_and_campaign_pipeline.md).

Modules:
- ``graph``     precedence graph of a SALBP instance: reachability, critical path, heads and tails;
- ``patterns``  constraint patterns P1, P2, P3 and the families forced / choice / mixed (spec §1.3);
- ``generate``  one candidate per (base, family, seed) and the acceptance checks 1-4 (spec §1.2, §1.4);
- ``prepare``   pipeline steps without Gurobi: derivation, CLI supervisors and guards with their checks (spec §2.1-§2.4);
- ``milp``      check 6 and the V1-V4 runs (spec §1.4.6, §2.5-§2.6): the only module that needs Gurobi;
- ``summary``   GEN/candidates.csv rebuilt from the candidate records.
"""
