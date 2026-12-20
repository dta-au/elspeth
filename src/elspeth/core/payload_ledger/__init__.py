"""Payload ledger: store identity, root provisioning and the binding recheck.

``provisioning`` binds one payload root to this Landscape's store identity and
returns a :class:`~elspeth.core.payload_ledger.binding.PayloadBinding`.
``binding`` holds that value and the recheck every ledger transaction runs
before it relies on the binding.
"""
