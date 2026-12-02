# ADR-05: Definition governance

**Date:** 2026-12-02

**Status:** Agreed in design discussion; draft pending formal repository acceptance.

## Context
This decision concerns a standalone, locally deployable agent execution engine intended to support Crows Nest, a modular assistant platform. Penny and Ava are the human-facing director agents; specialists execute delegated assignments independently. Backbone coordinates events and tasks through an adapter. See [system context and glossary](../SYSTEM-CONTEXT.md) for component responsibilities and terminology. The existing Engineering service is outside scope.

Definition governance requires a consistent policy across the generic runtime.

## Decision
Human approval for permanent creation, modification and activation

## Consequences
Versioning and approval workflow required.

## Verification
Trace to the relevant PRD requirement and demonstrate compliance in the build-plan release gates.
