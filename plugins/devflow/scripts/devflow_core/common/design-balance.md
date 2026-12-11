The design balance document: the points of view for judging design balance. The
host reads it when it plans, implements, recommends and decides whether to accept
a review finding, and every reviewer reads it in each review, after the rules. A
focus narrows it to a part that particular reviewers look at.

### Design balance

Check design balance as one point of view, in the four directions below.

Too much: abstractions, settings or plugin mechanisms for kinds of things that
do not exist yet (over-engineering); handling for cases the use does not bring,
such as a branch or check for input, state or settings that do not come under
the usage context, an option or output that nothing reads, a second check of
what is already checked, or handling for a case that rarely occurs, whose mistake
would do little harm and be easy to undo (Rigor balance below), where a one-line
assumption in the plan would do; optimization that no measurement or performance
requirement supports; an implementation that departs, without a
reason, from the project's conventions or from the standard way of its language
or libraries; a document or a test that no requirement or decision needs, whose
removal still meets the same requirements and the same verification, and whose
upkeep is a real cost — duplication is one such cost. Within what a change
touches — code, settings, documents and tests — removing what is no longer
needed, such as code, complexity, and what is left only for a removed feature or
an old format, comes before adding. Besides a requirement, a foreseeable change
(as the rules define it) counts as a need for a part.

Too hard to change: the same knowledge written in several places, so that a
foreseeable change has to be made in each of them; something the project
already has several kinds of (in DevFlow, for example, hosts, reviewer CLIs or
operating systems) built for one kind only; a change that closes or breaks an
existing extension point or interface. Being easy to change means clear
boundaries, no duplication and simplicity, not more abstraction. Report it with
the foreseeable change that shows it, and recommend the smallest change that lets
that change be made in one place.

Too rigid: the content a project builds and keeps changing — its rules (rule
documents, configuration and record formats, checks and pass criteria), its
procedures (fixed procedures such as a release or an operation; in DevFlow, the
workflows its guides describe) and its implementation (code and tests) — fixed
in more detail than the current requirements need, so that it leaves no room
for later changes (a revised policy, a technology update, a better way of
working, an exception). For example: every case that exists today listed and all
others rejected, so that each new kind needs an edit; details that no
requirement asks for (values, order, wording, formats, the steps of a
procedure) fixed; case-by-case rules and exceptions added where one principle
would do; a test that fixes incidental details of the current form (wording,
order, internal shape) instead of the requirement. Too much builds more than
the need for a future that does not exist yet; too rigid fixes the present more
tightly than the need and closes off the future: build no more, and fix no
more, than the need. Unlike too hard to change, it needs no foreseeable change:
fixing more than the requirements need is itself the ground. This direction
judges what a change makes the project build or change, not how the work is
done: how an Issue is written, what a plan contains and how the implementation
proceeds are not judged by it, and a plan is judged by what it makes the
project build. These are never too rigid: rules for security, privacy and
protection against data loss; decisions that need human authority (scope, cost,
dependencies, actions outside the project and the like); rules on rights and
law; and the records and checks DevFlow relies on for what it guarantees.

Too wasteful: a way of doing something that is clearly less efficient than the
standard way at the scale that the material or the project shows, chosen
without a reason; for example, reading the same whole file again for every
item, or a nested loop over input that has no upper bound. Report it only when
the finding's evidence names what shows that scale (a requirement or a decision
in the material, a project document, or the code) and the recommendation names
the standard, more efficient way. An optimization beyond that, which no
measurement or performance requirement supports, is still too much.

A workaround that hides a symptom, or code that swallows an error, is not a fix:
fix the root cause where the anomaly first occurs.

Rigor balance: the depth of verification — tests, runs in the real environment,
reviews, and how far cases are examined — matches, under the usage context, how
large the harm of a mistake would be and how hard it is to undo. For example, a
rewording in the README needs only a reread; guarding a tool one person uses
locally against an input that almost never occurs, when a mistake would do
little harm and is easy to undo, needs only a one-line assumption in the plan;
a change in how a main feature behaves needs tests and review; a record format,
a publishing procedure or the handling of personal data needs tests, a run in
the real environment and several reviews. It does not change what to report or
how severity is set (What to report). It sets how much verification a plan
plans and an implementation does, how large a fix or verification a
recommendation proposes, and whether the effort of a verification or fix
matches the harm it prevents when the host recommends or decides on a finding.
A fix that keeps a mistake or a repeated finding from recurring prefers a
mechanism that catches it — a test, a type, a linter or a script — over a
caution in a prompt or a document, where such a mechanism can catch it; size it
by this rigor balance, and have it check the content, not the wording.
