---
title: "Do you need to qualify a code generator under DO-178C?"
description: "Not if you verify its output as you would verify hand-written code. When DO-178C tool qualification applies, the TQL table, and what to put in the PSAC."
---

# Do you need to qualify a code generator under DO-178C?

Not if you verify the generated code as you would verify hand-written code. Qualification is needed when a tool
eliminates, reduces or automates a process of DO-178C and its output is not verified as section 6 of DO-178C describes.
Leaving the generator unqualified saves you typing, but by itself none of the verification effort.

!!! note "General information, not certification advice"
    DO-178C and DO-330 are paid documents and this page does not reproduce them. It relies on the public sources it
    links to, and the wording that counts is in section 12.2 of your copy. Agree your approach with your certification
    authority or designee (DER) before you depend on it.

## When does a tool need qualification?
Frédéric Pothon's paper on [dissimilar tools](https://www.adacore.com/uploads/books/Dissimilar_Tools_V1.pdf)
(page 6, and page 28 for the parallel rule in DO-330) reads the rule this way: the question arises when a tool replaces
work without its output being verified, and it goes away when the output is fully verified under section 6 of DO-178C.
That leaves two routes (our reading, not the standard's words):

| | Generator not qualified | Generator qualified |
|---|---|---|
| Who finds a generator error | your verification of every generated file | the tool's own development and verification |
| Work on the generated code | the same as for hand-written code | reduced, as far as the approved credit goes |
| Work on the tool | control its version and options | tool life cycle data according to DO-330 |

An FAA research handbook of 2007, [DOT/FAA/AR-06/35](https://www.faa.gov/sites/faa.gov/files/aircraft/air_cert/design_approvals/air_software/AR-06-35.pdf)
(section 2), reports that many development tools were used on certification projects without qualification,
because checking the output can take much less effort. It dates from DO-178B and is not FAA policy.

## What does "verify it like hand-written code" mean?
Do what your software level asks for hand-written code. The table is our own reading, not a list from the standard, and
not every level needs all of it:

| Activity | On generated code | Can a tool do it? |
|---|---|---|
| Review against low-level requirements and architecture | does each function do what its requirement says, and nothing else? | partly |
| Review against the code standard | your standard has to fit generated code too | yes, for the rules the checker covers |
| Traceability | from each requirement to code, and no code without a requirement | links yes, their correctness needs review |
| Requirements-based tests, normal range | expected results come from the requirements, not from the code | running them yes; expected results need an independent source |
| Robustness tests | out-of-range values, truncated input, bad checksums | as above |
| Structural coverage | measured with the requirements-based tests | measuring yes, explaining the gaps no |
| Data and control coupling | between the generated code, its runtime and your code | partly |
| Stack use, timing, arithmetic accuracy | on your target and compiler | partly |

Pothon (pages 13 and 14) reaches a similar split for the source code objectives of Table A-5: stack use, timing and
floating-point arithmetic need more than a tool.

The level decides how much. [Rapita Systems](https://www.rapitasystems.com/do178c-testing) summarises DO-178C this way:
statement coverage and data and control coupling from level C, decision coverage added at B, MC/DC added at A, and no
structural coverage listed for D. The number of objectives that need an independent verifier grows with the level. At
level A, object code that the compiler adds and that cannot be traced to the source code has to be verified too
([LDRA](https://ldra.com/wp-content/uploads/ldra/Object_Code_Verification_and_Objective_A7-9_v2.1.pdf) on objective 9
of Table A-7). Check the Annex A tables of your copy.

**The question moves to the verification tool.** If a checker replaces your code review and nobody checks its
results, you have to ask of the checker what you asked of the generator. Pothon (page 6) describes one pattern: a
tool that has itself been through qualification verifies the generator's output, and reviews cover the rest.

## When is qualifying the generator worth it?
When you want credit for work you no longer do, such as fewer reviews or fewer low-level tests of the generated code.
Pothon (page 6) notes that verifying the output of an unqualified generator does not earn that reduction in testing.

Section 12.2 sorts tools by three criteria. In our words, after Pothon (page 5) and
[Rapita Systems](https://www.rapitasystems.com/do-330):

1. The output becomes part of the airborne software, so the tool could insert an error. A code generator is here.
2. The tool automates verification and could miss an error, and its result is used to justify eliminating or reducing
   verification processes other than the one it automates, or development processes that could affect the airborne
   software. Check section 12.2 of your copy for the exact wording.
3. The tool could miss an error, and criterion 2 does not apply.

The criterion and the software level give the tool qualification level (TQL), from TQL-1, the most demanding, to TQL-5:

| Software level | Criterion 1 | Criterion 2 | Criterion 3 |
|---|---|---|---|
| A | TQL-1 | TQL-4 | TQL-5 |
| B | TQL-2 | TQL-4 | TQL-5 |
| C | TQL-3 | TQL-5 | TQL-5 |
| D | TQL-4 | TQL-5 | TQL-5 |

Every cell agrees with Table 2 of [FAA AC 20-115D](https://www.faa.gov/documentLibrary/media/Advisory_Circular/AC_20-115D.pdf),
which maps the older DO-178B tool types to these levels, and with the table of Rapita Systems. EASA's
[AMC 20-115D](https://www.easa.europa.eu/en/document-library/easy-access-rules/online-publications/easy-access-rules-acceptable-means?page=22)
has the same Table 2. Both authorities accept section 12.2 with DO-330 (ED-215
in Europe) as a method; DO-330 holds the objectives for each level.

## What if one tool generates both the code and the tests?
Then a single mistake can be in both, and the tests pass. If the generator reads a field as big-endian and the ICD
says little-endian, the generated test expects big-endian too, and full coverage does not show it.

What reduces the risk:

- **Expected values from another source.** A person writes them from the requirement or the ICD, not from the output.
- **Golden bytes from the ICD.** Write example frames down before the generated code runs.
- **A separate implementation.** It helps against coding errors. It does not help if both read the same wrong input.
- **Review of the input.** Review the model or schema against the ICD line by line.

Pothon (page 7) lists what weakens the independence of two tools: shared libraries, a shared compiler or interpreter,
and one tool being able to affect the other's output.

## What will the authority ask, and what goes in the PSAC?
We found no public checklist for unqualified generators. Reviewers have been told to look for:

- **Every tool, with a reason.** FAA [Order 8110.49 Change 2](https://www.faa.gov/documentLibrary/media/Order/FAA_Order_8110_49_w-chg_2.pdf)
  (paragraph 9-3c) wanted the PSAC to list all software tools and to justify why each one does or does not need
  qualification. [Order 8110.49A](https://www.faa.gov/documentLibrary/media/Order/FAA_Order_8110.49A.pdf) replaced it
  in 2018, so treat this as good practice, not a current rule.
- **The generator in the plans.** The FAA's [DO-178B/C differences tool](https://www.faa.gov/sites/faa.gov/files/aircraft/air_cert/design_approvals/air_software/differences_tool.pdf),
  a guide and not policy, tells the reviewer to confirm that the plans discuss an autocode generator together with its
  qualification effort. The part we read does not address unqualified generators directly.
- **Known problems and changes.** The same guide asks for an assessment of known tool problems, and an impact analysis
  when the generator or its options change.

Our own suggestion for the PSAC entry of an unqualified generator, not a quotation of the standard: name the tool and
version, say what it produces, state that no credit is claimed for it, and say which activities verify its output and
which tools they rely on. Raise it early: your authority may see the case differently.

## What should you look for in an unqualified generator?
This list is engineering judgement, not a list from the standard:

| Property | Why it matters | How to check |
|---|---|---|
| Readable, plain code | someone has to review it; AR-06/35 (section 3.3) recommends simple generated code | read one full file before you decide |
| Deterministic output | a difference then means a changed input or tool | generate twice, compare the directories |
| No heap | no allocation failure or fragmentation to analyse | list the undefined symbols of the object files |
| No recursion | stack use can be bounded | build a call graph and look for cycles |
| Trace comments | the reviewer finds the requirement from the code | pick five functions and follow them back |
| Fixed version, recorded in the output | you know which tool made which file | read the file header |
| Reproducible build | you can recreate the baseline years later | rebuild in a clean environment |
| No manual edits needed | an edit is lost at the next generation | regenerate over the committed files |

NASA asks for more in [NPR 7150.2D](https://soma.larc.nasa.gov/STP/DYNAMIC/pdf_files/NPR_7150.2D%20SW%20Eng.pdf)
(section 3.8.1, SWE-146): verification and validation of the generator itself (item a) and of the generated code, to the
same standards as hand-written code (item d), plus configuration control and a policy for manual changes. These are not
DO-178C requirements.

## Where does WireForge stand?
WireForge generates C++17 or C99 code for binary message interfaces from a model of the ICD. **It is not a qualified
tool.** Its output goes through your verification process like hand-written code, and so does the hand-written runtime
library that the generated code uses.

With `avionics`, a copy of `examples/02_multi_interface_avionics`, generating twice gives the same files:

```console
$ wireforge generate avionics -o r1 --tests
generated avionics_demo in r1
$ wireforge generate avionics -o r2 --tests
generated avionics_demo in r2
$ diff -r r1 r2 && echo identical
identical
```

The generated C++ carries its origin. This is from `model.hpp`, shortened at `...`:

```cpp
/// @brief Position solution sent to nodeA.
/// Defined in messages/nav.yaml:3 (/messages/NavSolution).
/// Requirements: HLR-NAV-001, HLR-NAV-002; LLR-NavSolution.LAYOUT, LLR-NavSolution.SIZE,
/// ...
struct NavSolution {
```

The generated C99 code does not have these comments. In version 0.5.1 the traceability document gives C++ file and line
numbers only, so for C99 you make the link from requirement to code yourself. The generated tests record the
low-level requirement ids for both languages.

**The same-source risk applies here too.** The code and most generated tests come from the same model. To see it, copy
the example to `wrong`, and in `interfaces/our_to_nodeA.yaml` change `endian: big` to `endian: little`. The example has
*requirement vectors*, frames and values written by hand, and they refuse the wrong model:

```console
$ wireforge validate wrong
wrong/vectors/vectors.yaml:28: /vectors/nav_solution_nominal: [SR-22] vector nav_solution_nominal (profile platformA): decodes with status ConstMismatch, expected Ok
wrong/vectors/vectors.yaml:50: /vectors/nav_solution_bad_checksum: [SR-22] vector nav_solution_bad_checksum (profile platformA): decodes with status ConstMismatch, expected ChecksumMismatch
```

Delete the `vectors` directory of that copy, and the wrong model is valid and all its generated tests pass:

```console
$ rm -r wrong/vectors
$ wireforge validate wrong
wrong: OK
$ wireforge test wrong -o out
...
100% tests passed, 0 tests failed out of 232
```

So write [vectors](../SCHEMA_SPEC.md#18-requirement-test-vectors) from the ICD for every message. For C++ they also
become generated tests; for C99 only validation checks them.

`wireforge docs` writes [evidence for your process](../LIFECYCLE.md): low-level requirements, test specification,
traceability, review checklists, results and coverage of a run you supply, and a mapping to the level C objectives.
The limits:

- The mapping covers level C only. Decision coverage, MC/DC and object code coverage are marked as yours.
- High-level requirements, target tests, planning, quality assurance and certification liaison are yours.
- WireForge answers the checklist items it can decide itself (`[auto: PASS]`); the others stay open for a reviewer.
- Its low-level requirements come from the same model as the code, so checking the code against them can repeat a model
  error. Review them against your high-level requirements and the ICD.
- Its validation, tests, traceability, coverage report and checklist answers come from an unqualified tool too. If one
  of them replaces a review or analysis of yours, verify its result or raise it with your authority.
- Coding rules need your own checker.
- The ReqIF export is untried with commercial requirements tools.

See also [Fitting WireForge into a DO-178C process](../DO178C.md), [Safety and traceability](../SAFETY.md) and
[How to manage an ICD as code](icd-as-code.md). WireForge is free for development, evaluation and
CI; production use needs a commercial license. The generated code and its runtime are yours under MIT.
