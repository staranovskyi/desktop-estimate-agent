# Engineering notes: resolving reference codes from work descriptions

Working notes on how a free-text work description maps to a reference code. They
are the reasoning behind the `check_codes` audit and the direction for an
automated resolver. Abstract by design; they contain no project data.

## Two-level resolution

- **Coarse:** classify the work into a collection/family (a demolition family, an
  earthworks family, a transport series).
- **Fine:** locate the exact norm inside that family.

## Rules

**Matching key is "name + unit", not name alone.** The unit separates near-twins
and cuts false candidates (loading per 100 t vs manual per t; removal per m3 vs
full removal per 100 m2).

**Parametric families go by a lattice, not by examples.** Reconstruct the family
coordinates once (norm = base block + axis x step + group), then interpolate
unseen combinations instead of enumerating hundreds of cases.

**Some relations are structural, not lexical.** Demolition is a base install norm
plus a demolition coefficient (there is no separate demolition code). An
"add per further N m" norm is a dependent multiplier that pairs with its "up to N"
base line. Some items drag a paired accompanying position (e.g. returned scrap).

**Generic names are classes, not norms.** A class-level description needs a
subtype to fix the code, and the subtype often comes from geometry or neighbouring
rows rather than the name. On such rows the resolver stops and asks.

**A derived code is a candidate until verified.** Any code produced by analogy or
formula is checked against a corpus of real estimates before it is trusted: the
formula proposes, the corpus confirms.

## Direction

A resolver following these rules chains: family classifier -> lattice models of
parametric families -> corpus verifier -> link rules (demolition + coefficient,
add-multiplier, accompanying items) -> stop-and-ask on class-level names. A useful
first step is an offline "name + unit -> code" index built from a batch of real
estimates to test against.
