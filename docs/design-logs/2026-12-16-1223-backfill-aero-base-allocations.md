---
date: 2026-12-16T12:23
type: feature
status: proposed
trigger: api-change
touches:
  - hrusha/adapters/aero.py
  - hrusha/service/aero_sync.py
  - hrusha/ledger/store.py
  - hrusha/cli.py
related:
  - 2026-07-09-1317-sync-caching-and-claimables-fix.md
  - 2026-09-14-1520-one-sync-at-a-time.md
supersedes: null
commit: null
pr: null
---

# Backfill Aero allocations on Base

## Context

Hrusha tracks legacy Aerodrome votes by week. Aero's sAERO positions allocate
continuously through a different set of contracts.

## Problem / Goal

Collect Base stakes, allocation activity, and claims while preserving the
legacy ledger and its reporting semantics.

## Decision

Add Aero tables and an explicit `hrusha aero-sync` command. Use finalized
Base logs for history and contract reads at the same finalized block for
current positions. Store exact raw token amounts.

## Alternatives Considered

- Reuse the legacy vote tables. Their keys and reporting periods describe
  weekly Aerodrome votes.
- Index all Aero pools and networks together. Base covers the initial scope
  and lets the importer use the existing database sync lock.

## Implementation Notes

Wallet scans discover stake IDs from escrow transfers. Each discovered stake
gets its own event checkpoint so retries and new wallets can replay safely.
Store gauge requests as history and read effective allocations separately.
Claim records come from payout logs emitted by reward managers registered
in the Base FactoryRegistry at the payout block. Persist the recipient for downstream accounting.

## Follow-ups

Add migration accounting, reward valuation, and the dashboard in later
steps. Use chain-aware ledger identities before ingesting other networks.
