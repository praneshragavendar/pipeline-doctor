---
name: python-design-patterns
description: Maintainable Python design. Use when relevant to PipelineDoctor engineering changes.
---

# Maintainable Python design

Separate I/O, policy, and domain logic. Prefer typed dataclasses and pure functions; inject clocks, subprocess and providers at testable seams. Avoid speculative factories and inheritance. Test public behavior, error paths and compatibility.
