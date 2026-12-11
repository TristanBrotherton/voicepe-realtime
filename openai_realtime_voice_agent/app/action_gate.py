"""Confirmation gate for consequential actions, enforced below the model.

Unlocking a door, opening a garage or gate, or disarming an alarm must not
happen on a single (possibly misheard, possibly overheard) utterance. The
gate sits in the tool-execution wrapper — the same place speaker gating
lives — so no prompt can talk the model past it:

1. A consequential call is NOT executed. The model gets a
   ``confirmation_required`` result carrying a short-lived ``confirm_id`` and
   is told to ask the user.
2. ``confirm_action(confirm_id)`` executes the original call only if
   - the request is still pending (default 30 s) on the SAME device,
   - the user has spoken again since the question (a new end-of-utterance
     on that device), and
   - no new wake started a different conversation in between.

What counts as consequential (``confirm_actions`` option, comma separated):
  lock     unlocking (Assist: HassTurnOff on the lock domain), opening locks
  garage   opening covers with device_class garage
  gate     opening covers with device_class gate
  door     opening covers with device_class door
  alarm    any alarm_control_panel action
Targets are taken from the tool arguments (domain/device_class) or resolved
from the entity name through Home Assistant's state list; a name that cannot
be resolved but reads like one of these targets ("front door", "garage") is
treated as consequential. Exposed scripts whose name/description mention
unlocking, disarming, garages or gates are gated, and ``confirm_tools`` adds
explicit tool names. Requests to the external agent (``ask_openclaw``) that
ask for such an action are gated by the same wording check. A message passed
to a project as the owner (``message_project``) is always gated, and its
confirmation question reads the message back.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

from app.list_names import resolve_list_name

logger = logging.getLogger(__name__)

ALL_RULES = ("lock", "garage", "gate", "door", "alarm")
DEFAULT_RULES = ",".join(ALL_RULES)

_OPEN_INTENTS = {"HassTurnOn", "HassSetPosition", "HassOpen", "HassOpenCover"}
_UNLOCK_INTENTS = {"HassTurnOff", "HassUnlock", "HassOpen"}
_NAME_HINTS = {
    "lock": re.compile(r"\b(lock|deadbolt)\b", re.I),
    "garage": re.compile(r"\bgarage\b", re.I),
    "gate": re.compile(r"\bgate\b", re.I),
    "door": re.compile(r"\bdoor\b", re.I),
    "alarm": re.compile(r"\b(alarm|security system)\b", re.I),
}
_TOOL_TEXT_HINTS = re.compile(
    r"\b(unlock\w*|disarm\w*|garage|gates?|open\w*\s+(the\s+)?(front|back|side|garage)?\s*door)\b", re.I
)
_AGENT_REQUEST_HINTS = re.compile(
    r"\b(unlock\w*|disarm\w*|(open|raise|lift)\w*\s+(the\s+|my\s+)?(garage|gate|front door|back door|side door|door)"
    r"|(turn|switch|shut)\s+off\s+(the\s+)?(alarm|security))\b",
    re.I,
)


def _canonical_tool_name(function_name: str) -> str:
    """Return the MCP tool name without an optional server namespace.

    Home Assistant may expose intent tools as either ``HassTurnOff`` or a
    namespaced form such as ``intent__HassTurnOff``.  Safety classification
    must use the actual intent name; otherwise a namespaced intent falls
    through to the generic description scanner, where words such as "lock"
    in the broad tool description can incorrectly gate every ordinary switch
    or helper action.
    """
    return str(function_name or "").rsplit("__", 1)[-1]


def _names_the_target(spoken: str, entity_name: str) -> bool:
    """Does ``spoken`` really name this entity, for rewriting a call's domain?
    The directory also returns entities whose whole name is a part of what was
    said, which is right for the safety check (it only makes a call stricter)
    but not here: a switch called "Light" took "Voice PE Test Light" for its
    own and turned domain "light" into "switch", so nothing matched."""
    said, name = _normalise_target_words(spoken).split(), _normalise_target_words(entity_name).split()
    if not said or not name:
        return False
    if len(name) >= len(said):
        return True  # the same name, or what was said is a part of this name
    return len(name) >= 2 and 2 * len(name) >= len(said)


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value]
    return [str(value)]


def _normalise_target_words(value: Any) -> str:
    """Lower-case a spoken target while ignoring harmless articles."""
    words = re.findall(r"[a-z0-9]+", str(value or "").lower())
    return " ".join(word for word in words if word not in {"a", "an", "the"})


@dataclass
class EntityInfo:
    entity_id: str
    name: str
    domain: str
    device_class: str = ""


@dataclass
class GateDecision:
    requires_confirmation: bool
    summary: str = ""
    rule: str = ""


@dataclass
class PendingAction:
    confirm_id: str
    device_id: str
    function_name: str
    arguments: Dict[str, Any]
    handler: Callable[..., Awaitable[Any]]
    summary: str
    created: float
    user_turn_seq: int
    wake_seq: int
    armed_user_turn_seq: Optional[int] = None
    armed_source_audio_ms: Optional[float] = None


class EntityDirectory:
    """Friendly name -> domain/device_class lookup over HA's state list (cached)."""

    def __init__(self, fetch_states: Optional[Callable[[], Awaitable[list]]] = None,
                 fetch_area_entities: Optional[Callable[[str, str], Awaitable[list]]] = None,
                 ttl_s: float = 120.0, clock: Callable[[], float] = time.monotonic):
        self._fetch = fetch_states
        self._fetch_area = fetch_area_entities
        self._ttl = ttl_s
        self._clock = clock
        self._entities: List[EntityInfo] = []
        self._loaded_at = -1e9

    async def _refresh(self) -> None:
        if self._fetch is None or self._clock() - self._loaded_at < self._ttl:
            return
        try:
            states = await self._fetch()
        except Exception as e:
            logger.debug(f"entity directory refresh failed: {e!r}")
            return
        entities = []
        for state in states or []:
            entity_id = state.get("entity_id", "")
            attrs = state.get("attributes") or {}
            entities.append(EntityInfo(
                entity_id=entity_id,
                name=str(attrs.get("friendly_name") or entity_id),
                domain=entity_id.split(".", 1)[0],
                device_class=str(attrs.get("device_class") or ""),
            ))
        self._entities = entities
        self._loaded_at = self._clock()

    async def lookup(self, name: str) -> List[EntityInfo]:
        await self._refresh()
        needle = " ".join(str(name or "").lower().split())
        if not needle:
            return []
        exact = [e for e in self._entities if e.name.lower() == needle]
        if exact:
            return exact
        return [e for e in self._entities if needle in e.name.lower() or e.name.lower() in needle]

    async def in_domain(self, domain: str) -> List[EntityInfo]:
        await self._refresh()
        return [e for e in self._entities if e.domain == domain]

    async def lookup_area(self, area: str, domain: str) -> List[EntityInfo]:
        """Return entities HA itself assigns to an area, when that API is available."""
        await self._refresh()
        if self._fetch_area is None:
            return []
        try:
            entity_ids = await self._fetch_area(area, domain)
        except Exception as e:
            logger.debug("area entity lookup failed for %s/%s: %r", area, domain, e)
            return []
        wanted = {str(entity_id) for entity_id in entity_ids or []}
        return [entity for entity in self._entities
                if entity.entity_id in wanted and entity.domain == domain]


class ActionGate:
    def __init__(
        self,
        rules: Iterable[str] = ALL_RULES,
        extra_tools: Iterable[str] = (),
        directory: Optional[EntityDirectory] = None,
        tool_descriptions: Optional[Dict[str, str]] = None,
        window_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        requested = {r.strip().lower() for r in rules if r and r.strip()}
        # An unknown word ("doors", "valve") used to be accepted silently and
        # guarded nothing; say so at startup (#82).
        self.unknown_rules = sorted(requested - set(ALL_RULES))
        if self.unknown_rules:
            logger.warning(
                f"⚠️ confirm_actions: ignoring unknown {self.unknown_rules}; "
                f"valid words are {', '.join(ALL_RULES)} (use confirm_tools for specific tools)"
            )
        self.rules = requested & set(ALL_RULES)
        self.extra_tools = {t.strip() for t in extra_tools if t and t.strip()}
        self.directory = directory or EntityDirectory()
        self.tool_descriptions = dict(tool_descriptions or {})
        self.window_s = window_s
        self._clock = clock
        self._pending: Dict[str, PendingAction] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.rules or self.extra_tools)

    async def reconcile_arguments(self, function_name: str, arguments: Optional[dict]) -> Dict[str, Any]:
        """Correct stale HA target constraints when the named entity is unambiguous.

        Assist intent tools accept domain and device-class constraints, but models
        occasionally label helpers as switches or a gate as a garage. Passing a
        stale constraint makes Home Assistant reject an otherwise exact friendly-
        name match. Use the entity directory only when it yields one target;
        ambiguous and unresolved names are left untouched. Reconciliation happens
        before the safety check, so a mislabeled lock or gate becomes *more*
        restricted, never less.
        """
        args = dict(arguments or {})
        canonical_name = _canonical_tool_name(function_name)
        name = str(args.get("name") or "").strip()
        if not canonical_name.startswith("Hass") or not name:
            return args

        # To-do lists are matched by exact name, and the name was heard
        # ("teenie" for a list called Tini): use the one clearly closest list.
        if canonical_name in ("HassListAddItem", "HassListCompleteItem"):
            lists = [e.name for e in await self.directory.in_domain("todo")]
            resolved = resolve_list_name(name, lists)
            if resolved is not None and resolved != name:
                args["name"] = resolved
                logger.info("resolved to-do list for %s: %r -> %r", canonical_name, name, resolved)
            return args

        # Room voice assistants commonly hear "the light", "kitchen light",
        # or a follow-up of just "main".  Home Assistant treats ``name`` and
        # ``area`` as simultaneous constraints, so forwarding those generic
        # words literally makes an otherwise unambiguous room command fail.
        # Prefer the conventional exact ``<Area> Main`` entity when it exists.
        # This remains conservative: no exact unique target means no rewrite.
        areas = _as_list(args.get("area"))
        domains = {domain.lower() for domain in _as_list(args.get("domain"))}
        if len(areas) == 1 and (not domains or domains == {"light"}):
            area = " ".join(areas[0].split())
            spoken = _normalise_target_words(name)
            area_words = _normalise_target_words(area)
            generic = {
                "light", "lights", "main", "main light", "main lights",
                f"{area_words} light", f"{area_words} lights",
                f"{area_words} main", f"{area_words} main light",
                f"{area_words} main lights",
            }
            if spoken in generic:
                room_entities = await self.directory.lookup_area(area, "light")
                # Prefer ordinary primary-light names in a strict order. This
                # ignores indicator rings and secondary named bulbs without
                # hard-coding a household entity id. If a priority tier is
                # ambiguous, fail closed and let HA/model ask for clarification.
                priorities = (
                    f"{area_words} main", f"{area_words} light", "main", "light"
                )
                selected = None
                for preferred_name in priorities:
                    matches = [entity for entity in room_entities
                               if _normalise_target_words(entity.name) == preferred_name]
                    if len(matches) == 1:
                        selected = matches[0]
                        break
                    if len(matches) > 1:
                        break
                # Older Home Assistant installs may not expose area lookup.
                # The conventional exact <Area> Main fallback is still safe.
                if selected is None and not room_entities:
                    preferred = await self.directory.lookup(f"{area} Main")
                    preferred = [entity for entity in preferred if entity.domain == "light"]
                    if len(preferred) == 1:
                        selected = preferred[0]
                if selected is not None:
                    args["name"] = selected.name
                    name = selected.name
                    logger.info(
                        "resolved generic room light target for %s: %r in %s -> %s",
                        canonical_name,
                        arguments.get("name"),
                        area,
                        name,
                    )

        matches = [m for m in await self.directory.lookup(name) if _names_the_target(name, m.name)]
        if len(matches) != 1:
            return args
        actual_domain = matches[0].domain
        actual_device_class = matches[0].device_class
        supplied_domains = {domain.lower() for domain in _as_list(args.get("domain"))}
        if supplied_domains and supplied_domains != {actual_domain}:
            args["domain"] = [actual_domain]
            logger.info(
                "reconciled Home Assistant target domain for %s: %s -> %s",
                canonical_name,
                sorted(supplied_domains),
                actual_domain,
            )

        supplied_classes = {
            device_class.lower() for device_class in _as_list(args.get("device_class"))
        }
        if supplied_classes and not actual_device_class:
            # An entity without a device class (an input_boolean, a plain
            # switch) never matches a supplied one: Home Assistant answers
            # MatchFailedReason.DEVICE_CLASS ("Turn off the test switch" with
            # device_class "switch", Workshop 2026-10-16).
            args.pop("device_class", None)
            logger.info(
                "dropped Home Assistant target device class for %s: %s (the entity has none)",
                canonical_name,
                sorted(supplied_classes),
            )
        elif (supplied_classes and actual_device_class
                and supplied_classes != {actual_device_class.lower()}):
            args["device_class"] = [actual_device_class]
            logger.info(
                "reconciled Home Assistant target device class for %s: %s -> %s",
                canonical_name,
                sorted(supplied_classes),
                actual_device_class,
            )
        return args

    # -- classification ---------------------------------------------------
    def _target_rule(self, domain: str, device_class: str, intent: str, args: dict) -> str:
        domain = domain.lower()
        device_class = device_class.lower()
        if domain == "lock" and "lock" in self.rules and intent in _UNLOCK_INTENTS:
            return "lock"
        if domain == "alarm_control_panel" and "alarm" in self.rules:
            return "alarm"
        # A garage/gate/door class without a domain still means covers.
        if domain in ("cover", "") and device_class in ("garage", "gate", "door") and device_class in self.rules:
            if intent in _OPEN_INTENTS:
                if intent == "HassSetPosition":
                    try:
                        if float(args.get("position", 100)) <= 0:
                            return ""
                    except (TypeError, ValueError):
                        pass
                return device_class
        return ""

    def _name_rule(self, name: str, intent: str) -> str:
        """Fallback when Home Assistant cannot resolve the name: judge by wording.

        "Turn off the front door" may be a lock (Assist unlocks with
        HassTurnOff), so door-like names are treated as locks for unlock
        intents and as door covers for open intents.
        """
        name = name or ""
        if ("lock" in self.rules and intent in _UNLOCK_INTENTS
                and (_NAME_HINTS["lock"].search(name) or _NAME_HINTS["door"].search(name))):
            return "lock"
        for rule in ("garage", "gate", "door"):
            if rule in self.rules and intent in _OPEN_INTENTS and _NAME_HINTS[rule].search(name):
                return rule
        if "alarm" in self.rules and _NAME_HINTS["alarm"].search(name):
            return "alarm"
        return ""

    async def check(self, function_name: str, arguments: Optional[dict]) -> GateDecision:
        args = dict(arguments or {})
        canonical_name = _canonical_tool_name(function_name)
        if canonical_name == "confirm_action" or not self.enabled:
            return GateDecision(False)
        if canonical_name == "message_project":
            # Sent as the owner: always read back and confirmed first.
            project = " ".join(str(args.get("project") or "").split())[:60] or "the project"
            message = " ".join(str(args.get("message") or "").split())
            if len(message) > 240:
                message = message[:239].rsplit(" ", 1)[0] + "…"
            return GateDecision(True, f'pass this message to {project}: "{message}"', "project_message")
        if function_name in self.extra_tools or canonical_name in self.extra_tools:
            return GateDecision(True, f"run {function_name}", "confirm_tools")
        if canonical_name == "ask_openclaw":
            question = str(args.get("question") or "")
            if self.rules and _AGENT_REQUEST_HINTS.search(question):
                return GateDecision(True, f"ask the agent to: {question[:120]}", "agent_request")
            return GateDecision(False)
        if canonical_name.startswith("Hass"):
            domains = _as_list(args.get("domain"))
            classes = _as_list(args.get("device_class"))
            name = str(args.get("name") or "")
            for domain in domains or [""]:
                for device_class in classes or [""]:
                    rule = self._target_rule(domain, device_class, canonical_name, args)
                    if rule:
                        return GateDecision(True, self._summary(canonical_name, name or domain, rule), rule)
            if name:
                matches = await self.directory.lookup(name)
                for entity in matches:
                    rule = self._target_rule(entity.domain, entity.device_class, canonical_name, args)
                    if rule:
                        return GateDecision(True, self._summary(canonical_name, entity.name, rule), rule)
                if not matches:
                    rule = self._name_rule(name, canonical_name)
                    if rule:
                        return GateDecision(True, self._summary(canonical_name, name, rule), rule)
            elif "cover" in {d.lower() for d in domains} and not classes:
                # No name and no device class: the call reaches every cover in
                # its area (or the house), so "open the garage" sent as
                # {domain: cover, area: Garage} would open a garage door unasked.
                # Hold it when a garage, gate or door cover can be among them.
                areas = _as_list(args.get("area"))
                covers = await self.directory.lookup_area(areas[0], "cover") if len(areas) == 1 else []
                if not covers:  # area membership unknown: any cover may be reached
                    covers = await self.directory.in_domain("cover")
                for entity in covers:
                    rule = self._target_rule("cover", entity.device_class, canonical_name, args)
                    if rule:
                        target = f"the covers in {areas[0]}" if len(areas) == 1 else "all covers"
                        return GateDecision(True, self._summary(canonical_name, target, rule), rule)
            return GateDecision(False)
        # Exposed scripts and other tools: judge by name + description.
        text = f"{function_name} {self.tool_descriptions.get(function_name, '')}".replace("_", " ")
        if self.rules and _TOOL_TEXT_HINTS.search(text):
            return GateDecision(True, f"run {function_name}", "script")
        return GateDecision(False)

    @staticmethod
    def _summary(intent: str, target: str, rule: str) -> str:
        verb = {"lock": "unlock", "alarm": "change the alarm"}.get(rule, "open")
        return f"{verb} {target}".strip()

    # -- pending confirmations -------------------------------------------
    def _expire(self) -> None:
        now = self._clock()
        for key in [k for k, p in self._pending.items() if now - p.created > self.window_s]:
            self._pending.pop(key, None)

    def request(self, device_id: str, function_name: str, arguments: dict,
                handler: Callable[..., Awaitable[Any]], summary: str,
                user_turn_seq: int, wake_seq: int,
                require_prompt_boundary: bool = False) -> PendingAction:
        self._expire()
        for pending in list(self._pending.values()):
            if (pending.device_id == device_id and pending.function_name == function_name
                    and pending.arguments == arguments):
                if pending.wake_seq == wake_seq:
                    return pending
                # Held in an earlier conversation: take() can never accept it
                # now, so the repeated request gets a fresh hold and window.
                self._pending.pop(pending.confirm_id, None)
        pending = PendingAction(
            confirm_id=secrets.token_hex(3),
            device_id=device_id,
            function_name=function_name,
            arguments=dict(arguments),
            handler=handler,
            summary=summary,
            created=self._clock(),
            user_turn_seq=user_turn_seq,
            wake_seq=wake_seq,
            armed_user_turn_seq=None if require_prompt_boundary else user_turn_seq,
        )
        self._pending[pending.confirm_id] = pending
        logger.info(f"🔐 confirmation required on {device_id}: {summary} (id {pending.confirm_id})")
        return pending

    def take(self, confirm_id: str, device_id: str, user_turn_seq: int, wake_seq: int,
             affirmative: bool = True, reply_source_start_ms: Optional[float] = None):
        """Return (pending, None) when confirmation is valid, else (None, reason)."""
        self._expire()
        pending = self._pending.get(str(confirm_id or "").strip())
        if pending is None:
            return None, "no such pending action (it may have expired) — ask the user to repeat the request"
        if pending.device_id != device_id:
            return None, "that confirmation belongs to another device"
        if wake_seq != pending.wake_seq:
            self._pending.pop(pending.confirm_id, None)
            return None, "a new conversation started; the earlier request was cancelled"
        if pending.armed_user_turn_seq is None:
            return None, ("the confirmation question has not been spoken yet — ask it and wait "
                          "for the user's reply before calling confirm_action")
        if user_turn_seq <= pending.armed_user_turn_seq:
            return None, ("the user has not answered yet — ask the confirmation question and wait "
                          "for their reply before calling confirm_action")
        if not affirmative:
            return None, ("the user's latest utterance was not an explicit affirmative "
                          "confirmation; do not perform the action")
        if pending.armed_source_audio_ms is not None:
            if (reply_source_start_ms is None or
                    reply_source_start_ms <= pending.armed_source_audio_ms):
                return None, ("the affirmative reply could not be proven to start after the "
                              "spoken confirmation question; do not perform the action")
        self._pending.pop(pending.confirm_id, None)
        return pending, None

    def fence_after_prompt(self, confirm_id: str, user_turn_seq: int,
                           source_audio_ms: Optional[float] = None) -> None:
        """Require a user utterance after the confirmation prompt was spoken."""
        self._expire()
        pending = self._pending.get(str(confirm_id or "").strip())
        if pending is not None:
            pending.user_turn_seq = max(pending.user_turn_seq, user_turn_seq)
            pending.armed_user_turn_seq = user_turn_seq
            pending.armed_source_audio_ms = source_audio_ms

    def has_pending(self, device_id: str) -> bool:
        """A confirmation question for this device is still outstanding."""
        self._expire()
        return any(p.device_id == device_id for p in self._pending.values())

    def withdraw(self, confirm_id: str) -> None:
        """Forget one held action: its question was overtaken, so no reply,
        however it is armed, can confirm it any more."""
        self._pending.pop(str(confirm_id or "").strip(), None)

    def cancel_device(self, device_id: str) -> None:
        for key in [k for k, p in self._pending.items() if p.device_id == device_id]:
            self._pending.pop(key, None)


def confirmation_result(pending: PendingAction, window_s: float) -> dict:
    return {
        "status": "confirmation_required",
        "confirm_id": pending.confirm_id,
        "action": pending.summary,
        "instructions": (
            f"This action needs the user's confirmation and has NOT been done. Ask one short "
            f"yes/no question: confirm they want to {pending.summary}. Call confirm_action with "
            f"this confirm_id only if their next reply clearly says yes. If they say no or "
            f"anything else, do not call any tool. The request expires in {int(window_s)} seconds."
        ),
    }


def get_confirm_tool_definition() -> dict:
    return {
        "type": "function",
        "name": "confirm_action",
        "description": (
            "Carry out an action that was held for confirmation, after the user clearly said "
            "yes to your confirmation question. Never call this before the user has answered."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string", "description": "The confirm_id you were given"},
            },
            "required": ["confirm_id"],
        },
    }


def replace_arguments(params, function_name: str, arguments: dict):
    """Clone pipecat FunctionCallParams with the held call's name and arguments."""
    try:
        return dataclasses.replace(params, function_name=function_name, arguments=arguments)
    except TypeError:
        clone = type("HeldParams", (), {})()
        for key, value in vars(params).items():
            setattr(clone, key, value)
        clone.function_name = function_name
        clone.arguments = arguments
        return clone


def describe_args(arguments: dict) -> str:
    try:
        return json.dumps(arguments, sort_keys=True)[:200]
    except (TypeError, ValueError):
        return str(arguments)[:200]
