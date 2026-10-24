# SROVA Version 2.1 — Source and package provenance

This document identifies the accepted source inputs and frozen Debian
packages for SROVA Version 2.1 (`2.1-1`).

## Accepted source lineage

- Published V2.0 public-source parent:
  `2f0091bd987d696d3892f4b7c0acd599ab6f63ad`
- Accepted V2.1 application commit:
  `964a124f16b0ceb47d95f14e25d7cfe44070894f`
- Accepted AMD64/shared packaging commit:
  `021cfee374380a6d8d8d8be2040af73fbaddf3bd`
- Accepted ARM64-specific packaging commit:
  `5465ed958a1ccc5a697226bbe07a3178313afab3`

The accepted application `src/` tree has Git object ID:

`0a5436c20bec5e35a6bbf3c30b9fcda630fec1b4`

It is identical across the accepted application, shared packaging and ARM64
packaging revisions.

The ARM64-specific correction modifies `package.sh` and adds
`tests/test_arm64_portable_packaging.py`. It does not alter `src/`.

## Frozen Debian artifacts

The following checksums identify the accepted binaries, not a subsequent
rebuild of this public source snapshot.

| Architecture | Frozen package | SHA256 |
| --- | --- | --- |
| AMD64 | `srova_2.1-1_amd64.deb` | `0914d5babdcacc2fa04964d88013c4c55d87f75ebac34245612707eb88f807a1` |
| ARM64 | `srova_2.1-1_arm64.deb` | `b36bc589578d4eebb177baaa8b8b888e116d61643e53d06ca27700dae9601216` |

The AMD64 package was built from the accepted shared packaging lineage.
The ARM64 package was built with the additional ARM64 packaging correction.
Both packages were independently validated in their respective release
acceptance workflows.

## Relationship to this public snapshot

The accepted ARM64 source tree, before public documentation curation, is:

`3e2d13eb5fbf6319ba37a7e34978bfa0dd58a048`

This public release is a curated source snapshot based on that tree, with
documentation-only publication corrections. It retains the publicly
published V2.0 Git ancestry without exposing the intermediate engineering
commit history. The full accepted engineering lineage is retained in
protected release records.

The public source therefore includes both architecture-specific packaging
paths, but its eventual public Git commit is not asserted to be the original
build commit of either frozen Debian package.

The checksums above identify the exact frozen release artifacts. They are
not a claim of byte-for-byte reproducibility across arbitrary build hosts,
dependency states or build environments.

This repository does not contain the frozen Debian binaries, private
provider credentials or installed user/runtime state.
