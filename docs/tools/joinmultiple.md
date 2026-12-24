# JoinMultiple

Status: `L2_BASIC_IMPLEMENTATION`

Supported anchors:

- Input: repeated `Input`, `Input_2`, ...
- Output: `Output`

Implemented semantics:

- maps input order to Alteryx-style `#1`, `#2`, ... connections
- supports inner joins on configured fields
- supports record-position joins
- resolves output names after applying selections, wildcard expansion and explicit renames
- uses `Input_#N_<field>` to distinguish collisions among enabled fields. A unique field keeps its original spelling even if the saved projection still includes an automatic prefix.
- lets a downstream Select resolve a saved qualified reference to the same input's unique field. An explicit selection of the current name takes precedence.

Deferred semantics:

- exact non-joined-row behavior for every `OutputJoinOnly` mode
- full Alteryx select projection compatibility
