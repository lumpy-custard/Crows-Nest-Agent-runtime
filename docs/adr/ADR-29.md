# ADR-29: Configuration

**Date:** 2026-12-02

**Status:** Agreed in design discussion; draft pending formal repository acceptance.

## Context
This decision concerns a standalone, locally deployable agent execution engine intended to support Crows Nest, a modular assistant platform. Penny and Ava are the human-facing director agents; specialists execute delegated assignments independently. Backbone coordinates events and tasks through an adapter. See [system context and glossary](../SYSTEM-CONTEXT.md) for component responsibilities and terminology. The existing Engineering service is outside scope.

Configuration requires a consistent policy across the generic runtime.

## Decision
Hierarchical, versioned inheritance; lower levels cannot override mandatory rules

## Consequences
Record effective policy; existing Engineering excluded.

## Verification
Trace to the relevant PRD requirement and demonstrate compliance in the build-plan release gates.
