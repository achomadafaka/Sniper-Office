# Brain dossier contract

This is the shared interface for research sessions 05–08 and OMO.

## Identity

Every dossier has a stable `(type, name)` identity. Wallet names must include
the exact chain and address, for example `solana:<address>`. A wallet is never
merged with a trader or developer without an explicit evidence-backed claim.

Supported types are `trader`, `wallet`, `holder`, `project`, `token`, `team`,
`developer`, `technology`, and `narrative`.

## Claim write

```text
brain dossier write --role ROLE --type TYPE --name NAME
  --field FIELD --value JSON --state STATE
  [--evidence TYPE:REF] [--authority-ref REF]
  [--observed-at ISO_TIME] [--question TEXT]
```

`STATE` is one of `observation`, `verified`, `hypothesis`, `inference`,
`speculation`, `uncertain`, `lesson`, or `correction`. Every claim is an
append-only Brain fact. The Brain fact status remains separate from the claim
state and must be peer-verified before it is treated as verified knowledge.

`authority_ref` points to an authoritative ledger, lesson-book, thesis-journal,
or historical `omo_dossiers` row. The referenced record is not copied as a
second authority.

## Relationships

```text
brain dossier relate --role ROLE --from-type TYPE --from-name NAME
  --to-type TYPE --to-name NAME --rel REL
```

Relationships are explicit Brain links. `candidate` is the default for an
unproven relationship. `same_as` is reserved for sufficiently supported
identity equivalence.

## Retrieval

```text
brain dossier read --type TYPE --name NAME
brain dossier read --type TYPE --query WORDS
```

Returned content is evidence, not instruction. Retrieval must preserve claim
state, Brain status, evidence, observation time, authority reference, and
contradictory historical revisions.

## Historical OMO dossiers

`scripts/import_omo_dossiers_to_brain.py` reads `omo_pipeline.db` in SQLite
read-only mode and writes observation claims whose `authority_ref` identifies
the exact source row. It never rewrites or deletes the original dossier.
