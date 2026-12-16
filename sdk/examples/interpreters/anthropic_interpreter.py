#!/usr/bin/env python3
"""The four model seams, answered by Claude.

A SIBLING OF `hosted.py`, NOT A REPLACEMENT. It imports that program and
substitutes one function: the single call that reaches a provider. Everything
else - how a prompt is built, what the engine is told, how a reply is mapped
back onto the protocol's reply arms, which seam a message belongs to - is
`hosted.py`'s, unchanged.

That is deliberate and it is the whole point. Two adapters with their own
prompts would compare two prompt sets as much as two models, and the prompts
here have been corrected a dozen times against measured failures. Sharing them
means swapping `--config` swaps the provider and nothing else, so a difference
in behaviour is a difference in the model.

It also means a fix to a prompt lands on both, which is the usual reason a
second adapter rots.

WHAT IS NOT HERE. No transcriber and no speaker. Claude takes text and returns
text; speech is a separate service and the point of this file is to keep
testing the thinking while another provider's speech credits are unavailable.
`models.anthropic.yaml` leaves both seams unserved, and the engine then refuses
the operations they provide BY NAME rather than failing obscurely.

    python examples/interpreters/anthropic_interpreter.py [model]

Credentials come from the environment, as `hosted.py`'s do: ANTHROPIC_API_KEY,
or ANTHROPIC_AUTH_TOKEN, or a profile written by `ant auth login`. Nothing is
read from a file this repository can see.
"""

import io
import json
import os
import sys

# `hosted.py` is beside this file and is imported for everything except the
# provider call. Inserted at the front so a `hosted` further up the path
# cannot shadow it.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hosted  # noqa: E402

import anthropic  # noqa: E402


# Claude Haiku 5.5, chosen by the operator. Overridable by argument or
# environment.
#
# The cheapest of the family, which is the point here: these seams turn a
# sentence into a declared style and pick a tool from a list the engine
# already supplied, and whether that needs more than the smallest model is a
# measurement to make rather than an assumption either way.
MODEL = (
    sys.argv[1]
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-")
    else os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")
)

# Thinking depth. LOW BY DEFAULT, for a reason that is about this machine and
# not about the model.
#
# An appliance declares how long it tolerates silence from its controller -
# `control_timeout_ms`, six seconds on the machine this was built against -
# and concludes its controller has died if a heartbeat does not arrive. The
# engine keeps ticking while a model thinks, so a long answer does not kill a
# drink, but it does leave somebody standing at a machine that has said
# nothing. A seam that turns a sentence into a declared style has little to
# reason about; raise this where a seam turns out to need it.
EFFORT = os.environ.get("ANTHROPIC_EFFORT", "low")

# Room for an answer and for the thinking that precedes it. Thinking is always
# on for this model family and is billed as output, so a ceiling sized for the
# JSON alone truncates mid-thought and the reply arrives unparseable.
MAX_TOKENS = int(os.environ.get("ANTHROPIC_MAX_TOKENS", "8192"))

# A policy decline would otherwise end the turn with nothing, so where the
# model supports it the same request is re-run on a fallback inside the same
# call, routed by category. NOT EVERY MODEL OFFERS IT: Claude Haiku 5.5 has no
# server-side fallback, and sending the parameter to a model that does not take
# it fails the request outright - which would read as this seam being broken
# rather than as one parameter too many.
_FALLBACK = (
    {}
    if MODEL.startswith("claude-haiku")
    else {
        "betas": ["server-side-fallback-2026-07-01"],
        "fallbacks": "default",
    }
)

# What this provider's structured outputs will not accept, measured against
# the API rather than assumed. Three, and each costs something specific.
#
#   maxItems                     rejected outright
#   minItems other than 0 or 1   rejected
#   enum beside a UNION type     rejected, even where the values match:
#                                "Enum value 0 does not match declared type
#                                 '['integer', 'null']'"
#
# NONE OF THIS IS COSMETIC. The engine builds a shape per request so that a
# wrong answer cannot be formed: the candidate indices actually offered, and a
# cap of one step per goal. ADI-P 9.3 requirement 3 and 9.5 ask for exactly
# that, because a model told in prose that it may name one tool has been
# observed naming two, being shown the rule it broke, and naming the same two
# again.
#
# So on this provider some of that falls back to being refused after the fact
# instead of impossible to say. The engine's validation is unchanged and still
# holds; what is weaker is the shape. The relaxations are named on stderr once
# per run rather than left for somebody to deduce from a refusal rate.
#
# The enum is always the half kept: it is what stops a tool being named that
# was never offered, and a union type without it would permit any integer.


def _acceptable(node, relaxed):
    """The engine's schema in a form this provider accepts, naming what gave.

    Recursive, because the engine nests - the step bound sits on `steps`, the
    nullable indices on the reply object. Narrow by design: a schema needing
    none of this is passed through byte for byte as the engine built it.
    """
    if isinstance(node, list):
        return [_acceptable(item, relaxed) for item in node]
    if not isinstance(node, dict):
        return node

    out = {}
    for key, value in node.items():
        if key == "maxItems":
            relaxed.add("the cap on how many steps an answer may name")
            continue
        out[key] = _acceptable(value, relaxed)

    if isinstance(out.get("minItems"), int) and out["minItems"] > 1:
        relaxed.add("the floor on how many entries a list must carry")
        out["minItems"] = 1

    if isinstance(out.get("type"), list) and "enum" in out:
        # `null` was admissible through the union, so it stays admissible
        # through the enum: the engine sends these fields as null on every arm
        # but one, and dropping that would make them unsatisfiable.
        if "null" in out["type"] and None not in out["enum"]:
            out["enum"] = list(out["enum"]) + [None]
        del out["type"]

    return out


_already_said = False


def _trim(schema):
    """The schema to send, having said once what this provider would not take."""
    global _already_said
    relaxed = set()
    out = _acceptable(schema, relaxed)
    if relaxed and not _already_said:
        _already_said = True
        sys.stderr.write(
            "anthropic_interpreter.py: this provider's schema validator would not accept "
            + "; ".join(sorted(relaxed))
            + ". The engine still refuses an answer that breaks either, so "
            + "this is a weaker shape and not a weaker rule." + "\n"
        )
    return out


_client = anthropic.Anthropic()


def call_claude(system, user, schema):
    """One request, schema-constrained, returning the parsed object or None.

    The contract `hosted.py` relies on: None means the seam failed, and each
    caller decides what that means for it, because they fail in opposite
    directions - an interpreter asks, a chooser refuses.

    THE SCHEMA IS THE ENGINE'S, NOT THIS FILE'S. It arrives on the request and
    is passed through. Three faults in this SDK's own example backend came from
    a program substituting its own idea of a valid answer: the engine computed
    a narrower shape, sent it, and had it discarded one layer later. The
    engine's version limits a choice to the candidates actually offered and
    caps a plan at one step per goal; a hand-written one does neither.
    """
    acceptable = _trim(schema)

    # EVERYTHING SENT, BEFORE SENDING IT.
    #
    # `hosted.py` traces the prompt from inside the function this file
    # replaces, so substituting the provider call silently dropped it: a run
    # recorded the model's answers and not one of the questions. Which defeats
    # the only purpose the trace has, because a wrong answer and a right answer
    # to a prompt that was missing something look identical from outside.
    #
    # Found by needing it: a drink recorded a figure of zero, and the trace
    # that should have shown what the engine supplied held only replies.
    hosted._trace("SYSTEM", system)
    hosted._trace("USER", user)

    # And the shape asked for, which `hosted.py` does not trace because its
    # provider takes the engine's schema unaltered. This one does not, so what
    # went out is worth recording beside what came back.
    hosted._trace("SCHEMA", json.dumps(acceptable, indent=2))

    try:
        response = _client.beta.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={
                "effort": EFFORT,
                "format": {"type": "json_schema", "schema": acceptable},
            },
            timeout=hosted.REQUEST_TIMEOUT,
            **_FALLBACK,
        )
    except anthropic.APIStatusError as error:
        # Said plainly, because the two that actually happen read nothing alike
        # in a stack trace: an exhausted balance and a schema the API will not
        # accept. Both are the operator's to fix and neither is a model being
        # wrong.
        sys.stderr.write(
            "anthropic_interpreter.py: {} {}\n".format(error.status_code, _why(error))
        )
        return None
    except anthropic.APIConnectionError as error:
        sys.stderr.write("anthropic_interpreter.py: could not reach the API: {}\n".format(error))
        return None

    # A refusal that the fallback chain did not rescue. Distinguished from a
    # malformed answer because nothing is wrong with the request: saying so
    # lets an operator stop looking for a bug.
    if response.stop_reason == "refusal":
        detail = getattr(response, "stop_details", None)
        sys.stderr.write(
            "anthropic_interpreter.py: the request was declined ({})\n".format(
                getattr(detail, "category", None) or "no category given"
            )
        )
        return None

    # Truncated. The JSON is incomplete and parsing it would raise, so this is
    # reported as what it is rather than as a model that answered badly.
    if response.stop_reason == "max_tokens":
        sys.stderr.write(
            "anthropic_interpreter.py: the answer hit the {} token ceiling. Raise "
            "ANTHROPIC_MAX_TOKENS.\n".format(MAX_TOKENS)
        )
        return None

    text = next((b.text for b in response.content if b.type == "text"), None)
    if not text:
        sys.stderr.write("anthropic_interpreter.py: the reply carried no text block\n")
        return None

    hosted._trace("REPLY", text)

    try:
        return json.loads(text)
    except ValueError as error:
        sys.stderr.write("anthropic_interpreter.py: the reply was not JSON: {}\n".format(error))
        return None


def _why(error):
    """The API's own message, where it sent one."""
    try:
        return error.body["error"]["message"]
    except Exception:
        return str(error)


if __name__ == "__main__":
    # The substitution, and the only line that makes this file different from
    # running `hosted.py`.
    hosted.call_model = call_claude

    # So the banner `main` prints names the model that will actually answer.
    hosted.MODEL = MODEL

    hosted.main()
