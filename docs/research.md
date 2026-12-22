# Research context

SQL Memory v11 is the agent adapter for Ilyas Galiev's bachelor’s thesis *Online Personalization of Coding Assistants from User Corrections* at Innopolis University. The research question was whether ordinary SQL corrections could personalize future answers at a lower total token cost than repeatedly maintaining a user profile.

## What was measured

The final comparison used `gpt-5.4-mini-2026-03-17` and 12 methods. Six pairs of synthetic user histories each assigned different conventions to two users. Each user contributed four initial edits and six follow-up tasks. The evaluator compared delivered queries with reference results on six hidden databases. Joint success also required permitted syntax and compliance with all applicable form checks.

| Recorded outcome | Graph v11 | Full profile |
| --- | ---: | ---: |
| Joint successes | 69/72 | 68/72 |
| Correct computations | 69/72 | 71/72 |
| Form checks | 48/48 | 44/48 |
| Explicit overrides respected | 12/12 | 8/12 |
| Simulated corrections in the feedback block | 3 | 0 |
| Estimated charges for updates and generation | $0.07909 | $0.15085 |

Charges were 47.57% lower at the recorded token prices. The one-task gap in joint success does not establish superior or equivalent accuracy. All three graph failures occurred even though the generator received the required definition. The profile's failures fell in the fixed block, where no simulated feedback was issued.

The study did not measure human satisfaction or the cost of checking answers. Other models, tasks and host environments can yield different results.

## What ships here

The [runtime manifest](../skills/sql-memory-v11/scripts/origin.json) identifies the research snapshot, comparison archive and distributed modules. Versioned directories reflect inheritance and shared helpers. The adapter enters the v11 graph directly. Four modules contain selected definitions extracted from the original files to omit experiment runners, the model transport and scoring code.

An offline parity check replayed 51 updates and 72 answers from 12 histories using recorded model decisions. All 72 retrieved contexts and delivered queries matched the recorded run. This checks compatibility with those decisions. The [local tests](testing.md) use synthetic examples. The [research runner](../research/README.md) retrieves a [pinned evidence release](https://github.com/Ily17as/sql-pers/releases/tag/thesis-v11.0) for the thesis experiments. See the [reconstructed tables](../research/expected/THESIS.md) and [calculation guide](../research/RESULTS.md).
