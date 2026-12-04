"""Mock LLM provider: an OpenAI-compatible stand-in used as the test oracle.

It plays the role of an external service, so it must not import the rest of `verdict`.
Fault injection and the billing ledger are added on top of this skeleton in later milestones.
"""
