"""Payload ledger: store identity, root provisioning and the binding recheck.

``provisioning`` binds one payload root to this Landscape's store identity and
returns a :class:`~elspeth.contracts.payload_identity.PayloadBinding`.
``binding`` rechecks the stored registration inside each transaction that
uses that value.
"""
