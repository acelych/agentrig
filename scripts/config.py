#!/usr/bin/env python3
"""Interactive and CLI manager for AgentRig static configuration (~/.agents/agentrig/config.json)."""
from __future__ import annotations

import argparse
from copy import deepcopy
import inspect
import json
import os
from pathlib import Path
import shutil
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


def _maybe_reexec_python(argv: list[str]) -> None:
    """Re-exec under --python / PYTHON if explicitly requested."""
    target = None
    for i, arg in enumerate(argv):
        if arg == "--python" and i + 1 < len(argv):
            target = argv[i + 1]
            break
        if arg.startswith("--python="):
            target = arg.split("=", 1)[1]
            break
    if not target:
        return
    resolved = target if "/" in target else (shutil.which(target) or target)
    if not os.access(resolved, os.X_OK):
        print(f"✗ Python interpreter is not executable: {target}", file=sys.stderr)
        raise SystemExit(1)
    if Path(resolved).resolve() != Path(sys.executable).resolve():
        os.execv(resolved, [resolved, str(Path(__file__).resolve()), *argv])


_maybe_reexec_python(sys.argv[1:])

if sys.version_info < (3, 11):
    ver = ".".join(str(x) for x in sys.version_info[:3])
    print(
        f"✗ Python >= 3.11 is required, found {ver} ({sys.executable}). "
        "Activate a Python 3.11+ environment or pass --python <path>.",
        file=sys.stderr,
    )
    raise SystemExit(1)

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agentrig import (  # noqa: E402
    AgentConfigBuilder,
    EnvConfigBuilder,
    ApiFormat,
    Json,
    ModelSpec,
    ProviderConfigBuilder,
    ProviderSpec,
)
from agentrig.harness import HarnessFactory  # noqa: E402
import agentrig.harness as harness_pkg  # noqa: E402
from agentrig.utils.config import HarnessConfig, ProviderConfig  # noqa: E402

from _tui import (  # noqa: E402
    THEME,
    Option,
    edit_json_object,
    is_interactive_tty,
    mask_secret,
    pause,
    prompt_confirm,
    prompt_secret,
    prompt_text,
    render_panel,
    render_table,
    select_many,
    select_one,
    status_err,
    status_info,
    status_ok,
    status_warn,
)


def discover_harness_factories() -> list[type[HarnessFactory]]:
    factories: list[type[HarnessFactory]] = []
    for export in harness_pkg.__all__:
        candidate = getattr(harness_pkg, export)
        if (
            isinstance(candidate, type)
            and candidate is not HarnessFactory
            and issubclass(candidate, HarnessFactory)
            and not inspect.isabstract(candidate)
            and getattr(candidate, "name", "")
        ):
            factories.append(candidate)
    return sorted(factories, key=lambda cls: cls.name)


def sanitize_document(doc: dict | None) -> dict | None:
    if doc is None:
        return None
    copy = deepcopy(doc)
    providers = copy.get("provider_config")
    if isinstance(providers, list):
        for entry in providers:
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("api_key"), str):
                entry["api_key"] = mask_secret(entry["api_key"])
            headers = entry.get("headers")
            if isinstance(headers, dict):
                entry["headers"] = {
                    key: mask_secret(val) if isinstance(val, str) else val
                    for key, val in headers.items()
                }
    return copy


def parse_positive_int(raw: str, label: str) -> int | None:
    text = raw.strip()
    if not text or text.lower() in ("none", "null", "-"):
        return None
    if not text.isdigit() or int(text) <= 0:
        raise ValueError(f"{label} must be a positive integer or blank")
    return int(text)


def parse_efforts(raw: str) -> tuple[str, ...]:
    text = raw.strip()
    if not text or text.lower() in ("none", "null", "-"):
        return ()
    items: list[str] = []
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        if item not in items:
            items.append(item)
    return tuple(items)


class ConfigManager:
    """Interactive controller for AgentRig global config.json."""

    def __init__(self, root: Path | None) -> None:
        self.directory = EnvConfigBuilder.home(root) if root is not None else EnvConfigBuilder.home()
        self.config_file = self.directory / "config.json"

    def load(self) -> tuple[AgentConfigBuilder | None, dict[str, ProviderSpec], dict | None, str | None]:
        """Return the default blueprint, provider library, display document and load error."""
        if not self.config_file.exists() and not self.config_file.is_symlink():
            return None, {}, None, None
        try:
            providers = {spec.name: spec for spec in AgentConfigBuilder.getProviderList()}
            builder = AgentConfigBuilder.readHomeConfig()
            doc = Json.readFile(self.config_file)
            return builder, providers, sanitize_document(doc), None
        except Exception as error:
            return None, {}, None, str(error)

    def ensure_initialized(self, initial_sections: dict | None = None) -> AgentConfigBuilder | None:
        return self.apply_patch(None, {}, initial_sections or {})

    def apply_patch(
        self, builder: AgentConfigBuilder | None, providers: dict[str, ProviderSpec], patch: dict,
        *, native_model: bool = False,
    ) -> AgentConfigBuilder | None:
        try:
            if builder is not None and "default_options" in patch:
                # The JSON editor submits a complete replacement, including deleted keys.
                candidate = AgentConfigBuilder().harness.name(builder.harness.name())
                candidate.provider.provider(builder.provider.provider()).provider.model(builder.provider.model())
            else:
                candidate = AgentConfigBuilder(builder)
            updated_providers = dict(providers)
            provider_patch = patch.get("provider_config", {})
            for name, entry in provider_patch.items():
                if entry is None:
                    updated_providers.pop(name, None)
                else:
                    if not isinstance(entry, ProviderSpec) or entry.name != name:
                        raise ValueError("provider patch must contain matching ProviderSpec values")
                    updated_providers[name] = entry
            if "default_harness" in patch:
                candidate.harness.name(patch["default_harness"] or "native")
            selected = candidate.provider.provider()
            if "default_model" in patch:
                candidate.provider.model(patch["default_model"])
                model = candidate.provider.model()
                selected = None if model is None or native_model else updated_providers.get(model.provider)
            elif selected is not None and selected.name in provider_patch:
                selected = updated_providers.get(selected.name)
                if selected is None:
                    candidate.provider.model(None)
            candidate.provider.provider(selected)
            if "default_options" in patch:
                candidate.harness.options(patch["default_options"] or {})
            candidate.writeHomeConfig(providers=list(updated_providers.values()))
            action = "created" if builder is None else "saved"
            status_ok(f"{action} {self.config_file}")
            return candidate
        except (ValueError, TypeError, OSError) as error:
            status_err(f"failed to save config: {error}")
            return None

    # ── Rendering ─────────────────────────────────────────────────────────────

    def render_dashboard(
        self, builder: AgentConfigBuilder | None, providers: dict[str, ProviderSpec], load_err: str | None,
    ) -> None:
        if load_err is not None:
            render_panel(
                "AgentRig Config",
                [
                    ("File", str(self.config_file)),
                    ("Status", THEME.err(f"invalid: {load_err}")),
                ],
            )
            return

        if builder is None:
            render_panel(
                "AgentRig Config",
                [
                    ("File", str(self.config_file)),
                    ("Status", THEME.warn("not initialized")),
                    ("Providers", THEME.muted("0")),
                    ("Default Harness", THEME.muted("unset (defaults to native)")),
                    ("Default Model", THEME.muted("none")),
                    ("Default Options", THEME.muted("unset")),
                ],
            )
            return

        prov_summary = (
            f"{len(providers)} ({', '.join(providers)})"
            if providers
            else THEME.muted("0")
        )

        harness_text = THEME.accent(builder.harness.name())

        model = builder.provider.model()
        model_text = THEME.ok(model.format()) if model is not None else THEME.muted("none")

        opts_text = json.dumps(builder.harness.options(), ensure_ascii=False)

        render_panel(
            "AgentRig Config",
            [
                ("File", str(self.config_file)),
                ("Providers", prov_summary),
                ("Default Harness", harness_text),
                ("Default Model", model_text),
                ("Default Options", opts_text),
            ],
        )

    # ── Provider CRUD ─────────────────────────────────────────────────────────

    def flow_providers(self) -> None:
        while True:
            builder, providers, _, load_err = self.load()
            if load_err:
                status_err(load_err)
                return

            options: list[Option] = [
                Option("__add__", "+ Add provider", "register a new API provider", shortcut="a"),
            ]
            for name, spec in providers.items():
                headers_hint = f" · {len(spec.headers)} headers" if spec.headers else ""
                hint = f"{spec.api_format.value} · {spec.gateway} · {mask_secret(spec.api_key)}{headers_hint} · {len(spec.models)} models"
                options.append(Option(name, name, hint))
            options.append(Option("__back__", "Back", "return to main menu", shortcut="q"))

            choice = select_one(
                "Providers",
                options,
                subtitle=f"{len(providers)} configured",
                allow_cancel=True,
            )
            if choice is None or choice == "__back__":
                return
            if choice == "__add__":
                self.flow_add_provider(builder, providers)
            elif isinstance(choice, str) and choice in providers:
                self.flow_provider_detail(choice)

    def flow_add_provider(self, builder: AgentConfigBuilder | None, providers: dict[str, ProviderSpec]) -> None:
        def check_new_name(val: str) -> None:
            ProviderConfig.validateName(val)
            if val in providers:
                raise ValueError(f"provider '{val}' already exists")

        print()
        name = prompt_text(
            "Provider name",
            required=True,
            validator=check_new_name,
            hint="No spaces or control characters (e.g. openai, deepseek, local-vllm)",
        )
        if name is None:
            return

        api_format = select_one(
            "API format",
            [
                Option(ApiFormat.OPENAI_COMPATIBLE, "openai-compatible", "GET /models + POST /chat/completions"),
                Option(ApiFormat.OPENAI, "openai", "Native OpenAI API format"),
            ],
            allow_cancel=True,
        )
        if not isinstance(api_format, ApiFormat):
            return

        gateway = prompt_text(
            "Gateway URL",
            required=True,
            validator=ProviderConfig.validateGateway,
            hint="Absolute HTTP/HTTPS URL without query or fragment (e.g. https://api.example.com/v1)",
        )
        if gateway is None:
            return

        api_key = prompt_secret("API key", keep_existing=False)
        if api_key is None:
            return

        headers: dict[str, str] = {}
        if prompt_confirm("Configure custom HTTP headers (e.g. x-api-vkey)?", default=False):
            changed, value = edit_json_object("headers", None)
            if changed and value is not None:
                try:
                    ProviderSpec(name, api_format, gateway, api_key, (), value)
                except ValueError as error:
                    status_err(f"invalid headers: {error}")
                    return
                headers = dict(value)

        models: list[ModelSpec] = []
        if prompt_confirm("Fetch available models from /models now?", default=True):
            fetched = self._fetch_provider_models(name, api_format, gateway, api_key, headers)
            if fetched is not None:
                selected = self._pick_models_multi(fetched, preselected=set())
                if selected is not None:
                    models = selected

        try:
            spec = ProviderSpec(name, api_format, gateway, api_key, tuple(models), headers)
        except ValueError as error:
            status_err(str(error))
            return

        self.apply_patch(builder, providers, {"provider_config": {name: spec}})

    def flow_provider_detail(self, name: str) -> None:
        while True:
            builder, providers, _, load_err = self.load()
            if load_err or builder is None:
                return
            spec = providers.get(name)
            if spec is None:
                return

            headers_display = (
                ", ".join(f"{key}={mask_secret(val)}" for key, val in spec.headers.items())
                if spec.headers
                else "-"
            )
            render_panel(
                f"Provider: {name}",
                [
                    ("API Format", spec.api_format.value),
                    ("Gateway", spec.gateway),
                    ("API Key", mask_secret(spec.api_key)),
                    ("Headers", headers_display),
                    ("Models", str(len(spec.models))),
                ],
            )
            if spec.models:
                render_table(
                    ["Model", "Efforts", "Context", "Max Tokens"],
                    [
                        [
                            m.name,
                            ",".join(m.efforts) if m.efforts else "-",
                            str(m.context_window) if m.context_window is not None else "-",
                            str(m.max_tokens) if m.max_tokens is not None else "-",
                        ]
                        for m in spec.models
                    ],
                )

            choice = select_one(
                f"Manage '{name}'",
                [
                    Option("edit", "Edit connection", "api_format, gateway, api_key, headers", shortcut="1"),
                    Option("models", "Manage models", "fetch / add / edit / remove declared models", shortcut="2"),
                    Option("validate", "Validate connectivity", "test /models endpoint (and optional model)", shortcut="3"),
                    Option("delete", "Delete provider", "remove from config.json", shortcut="4"),
                    Option("back", "Back", "return to provider list", shortcut="q"),
                ],
                allow_cancel=True,
            )
            if choice is None or choice == "back":
                return
            if choice == "edit":
                self._edit_provider_connection(builder, providers, name, spec)
            elif choice == "models":
                self._manage_provider_models(name)
            elif choice == "validate":
                self._validate_provider(name, spec)
            elif choice == "delete":
                if self._delete_provider(builder, providers, name):
                    return

    def _edit_provider_connection(
        self, builder: AgentConfigBuilder, providers: dict[str, ProviderSpec], name: str, spec: ProviderSpec,
    ) -> None:
        default_idx = 0 if spec.api_format == ApiFormat.OPENAI_COMPATIBLE else 1
        api_format = select_one(
            "API format",
            [
                Option(ApiFormat.OPENAI_COMPATIBLE, "openai-compatible", "GET /models + POST /chat/completions"),
                Option(ApiFormat.OPENAI, "openai", "Native OpenAI API format"),
            ],
            default=default_idx,
            allow_cancel=True,
        )
        if not isinstance(api_format, ApiFormat):
            return

        gateway = prompt_text(
            "Gateway URL",
            default=spec.gateway,
            required=True,
            validator=ProviderConfig.validateGateway,
        )
        if gateway is None:
            return

        new_key = prompt_secret("API key", keep_existing=True, hint=f"Current: {mask_secret(spec.api_key)}")
        if new_key is None:
            return
        api_key = new_key if new_key else spec.api_key

        headers = dict(spec.headers)
        if prompt_confirm("Edit custom HTTP headers?", default=False):
            changed, value = edit_json_object("headers", headers or None)
            if changed:
                headers = {} if value is None else dict(value)

        updated_models = tuple(
            ModelSpec(
                provider=name,
                api_format=api_format,
                name=m.name,
                efforts=m.efforts,
                effort=m.effort,
                context_window=m.context_window,
                max_tokens=m.max_tokens,
            )
            for m in spec.models
        )
        try:
            new_spec = ProviderSpec(name, api_format, gateway, api_key, updated_models, headers)
        except ValueError as error:
            status_err(str(error))
            return

        patch: dict = {"provider_config": {name: new_spec}}
        current_default = builder.provider.model()
        if (
            current_default is not None
            and builder.provider.provider() == spec
            and current_default.api_format != api_format
        ):
            status_warn("default_model api_format will also be updated to match the provider")
            patch["default_model"] = ModelSpec(
                provider=current_default.provider,
                api_format=api_format,
                name=current_default.name,
                efforts=current_default.efforts,
                effort=current_default.effort,
                context_window=current_default.context_window,
                max_tokens=current_default.max_tokens,
            )

        self.apply_patch(builder, providers, patch)

    def _manage_provider_models(self, name: str) -> None:
        while True:
            builder, providers, _, _ = self.load()
            if builder is None:
                return
            spec = providers.get(name)
            if spec is None:
                return

            choice = select_one(
                f"Models for '{name}'",
                [
                    Option("fetch", "Fetch from /models & import", "merge selected remote models", shortcut="1"),
                    Option("add", "Add model manually", "specify name, efforts, context/max tokens", shortcut="2"),
                    Option("edit", "Edit existing model", "update efforts, context_window, max_tokens", shortcut="3", disabled=not spec.models),
                    Option("remove", "Remove models", "multi-select models to remove", shortcut="4", disabled=not spec.models),
                    Option("back", "Back", "", shortcut="q"),
                ],
                subtitle=f"{len(spec.models)} declared",
                allow_cancel=True,
            )
            if choice is None or choice == "back":
                return
            if choice == "fetch":
                fetched = self._fetch_provider_models(name, spec.api_format, spec.gateway, spec.api_key, spec.headers)
                if fetched is None:
                    continue
                existing_by_name = {m.name: m for m in spec.models}
                selected = self._pick_models_multi(fetched, preselected=set(existing_by_name))
                if selected is None:
                    continue
                selected_by_name = {m.name: m for m in selected}
                merged = []
                changed = 0
                for existing_model in spec.models:
                    fetched_model = selected_by_name.get(existing_model.name)
                    if fetched_model is not None and not existing_model.efforts and fetched_model.efforts:
                        merged.append(
                            ModelSpec(
                                provider=existing_model.provider,
                                api_format=existing_model.api_format,
                                name=existing_model.name,
                                efforts=fetched_model.efforts,
                                effort=existing_model.effort,
                                context_window=existing_model.context_window,
                                max_tokens=existing_model.max_tokens,
                            )
                        )
                        changed += 1
                    else:
                        merged.append(existing_model)
                seen = set(existing_by_name)
                for model in selected:
                    if model.name not in seen:
                        merged.append(model)
                        seen.add(model.name)
                        changed += 1
                if changed == 0:
                    status_info("no new models or efforts to update")
                    continue
                new_spec = ProviderSpec(name, spec.api_format, spec.gateway, spec.api_key, tuple(merged), spec.headers)
                self.apply_patch(builder, providers, {"provider_config": {name: new_spec}})
            elif choice == "add":
                model = self._prompt_model_spec(name, spec.api_format, existing_names={m.name for m in spec.models})
                if model is None:
                    continue
                new_spec = ProviderSpec(name, spec.api_format, spec.gateway, spec.api_key, (*spec.models, model), spec.headers)
                self.apply_patch(builder, providers, {"provider_config": {name: new_spec}})
            elif choice == "edit":
                picked = select_one(
                    "Select model to edit",
                    [Option(m, m.name, f"efforts={','.join(m.efforts) or '-'}") for m in spec.models],
                    allow_cancel=True,
                )
                if not isinstance(picked, ModelSpec):
                    continue
                edited = self._prompt_model_spec(name, spec.api_format, existing=picked)
                if edited is None:
                    continue
                updated_models = tuple(edited if m.name == picked.name else m for m in spec.models)
                new_spec = ProviderSpec(name, spec.api_format, spec.gateway, spec.api_key, updated_models, spec.headers)
                self.apply_patch(builder, providers, {"provider_config": {name: new_spec}})
            elif choice == "remove":
                to_remove = select_many(
                    "Select models to remove",
                    [Option(m.name, m.name) for m in spec.models],
                )
                if not to_remove:
                    continue
                remove_set = set(to_remove)
                kept = tuple(m for m in spec.models if m.name not in remove_set)
                new_spec = ProviderSpec(name, spec.api_format, spec.gateway, spec.api_key, kept, spec.headers)
                self.apply_patch(builder, providers, {"provider_config": {name: new_spec}})

    def _prompt_model_spec(
        self,
        provider: str,
        api_format: ApiFormat,
        *,
        existing: ModelSpec | None = None,
        existing_names: set[str] | None = None,
    ) -> ModelSpec | None:
        if existing is not None:
            model_name = existing.name
            status_info(f"editing model: {model_name}")
        else:
            def check_model_name(val: str) -> None:
                if existing_names and val in existing_names:
                    raise ValueError(f"model '{val}' already exists in provider '{provider}'")

            model_name = prompt_text("Model name", required=True, validator=check_model_name)
            if model_name is None:
                return None

        efforts_default = ",".join(existing.efforts) if existing and existing.efforts else ""
        efforts_raw = prompt_text(
            "Supported reasoning efforts (comma-separated, optional)",
            default=efforts_default,
            hint="e.g. low,medium,high (or leave blank / 'none')",
        )
        if efforts_raw is None:
            return None
        efforts = parse_efforts(efforts_raw)

        ctx_default = str(existing.context_window) if existing and existing.context_window is not None else ""
        ctx_raw = prompt_text(
            "Context window (optional integer)",
            default=ctx_default,
            validator=lambda v: parse_positive_int(v, "context_window"),
        )
        if ctx_raw is None:
            return None
        context_window = parse_positive_int(ctx_raw, "context_window")

        max_default = str(existing.max_tokens) if existing and existing.max_tokens is not None else ""
        max_raw = prompt_text(
            "Max output tokens (optional integer)",
            default=max_default,
            validator=lambda v: parse_positive_int(v, "max_tokens"),
        )
        if max_raw is None:
            return None
        max_tokens = parse_positive_int(max_raw, "max_tokens")

        try:
            return ModelSpec(
                provider=provider,
                api_format=api_format,
                name=model_name,
                efforts=efforts,
                effort=None,
                context_window=context_window,
                max_tokens=max_tokens,
            )
        except ValueError as error:
            status_err(str(error))
            return None

    def _fetch_provider_models(
        self, name: str, api_format: ApiFormat, gateway: str, api_key: str, headers: dict[str, str] | None = None,
    ) -> tuple[ModelSpec, ...] | None:
        status_info(f"fetching {gateway.rstrip('/')}/models (fetching model details) ...")
        try:
            spec = ProviderSpec(name, api_format, gateway, api_key, (), headers or {})
            models = ProviderConfigBuilder.getProvidedModelList(spec, fetch_details=True)
        except Exception as error:
            status_err(f"model discovery failed: {error}")
            return None
        with_efforts = sum(1 for m in models if m.efforts)
        with_limits = sum(1 for m in models if m.context_window is not None or m.max_tokens is not None)
        parts = []
        if with_efforts:
            parts.append(f"{with_efforts} with efforts")
        if with_limits:
            parts.append(f"{with_limits} with limits")
        suffix = f" ({', '.join(parts)})" if parts else ""
        status_ok(f"discovered {len(models)} model(s){suffix}")
        return models

    def _pick_models_multi(
        self, models: tuple[ModelSpec, ...], *, preselected: set[str],
    ) -> list[ModelSpec] | None:
        if not models:
            status_warn("gateway returned an empty model list")
            return []
        by_name = {m.name: m for m in models}
        picked_names = select_many(
            "Select models to include",
            [Option(m.name, m.name, f"efforts={','.join(m.efforts) or '-'}") for m in models],
            preselected=preselected,
        )
        if picked_names is None:
            return None
        return [by_name[n] for n in picked_names if isinstance(n, str) and n in by_name]

    def _validate_provider(self, name: str, spec: ProviderSpec) -> None:
        target_model: ModelSpec | None = None
        if spec.models:
            choice = select_one(
                "Validation target",
                [
                    Option("__provider__", "Provider reachability only", "GET /models"),
                    *[Option(m, f"Model: {m.name}", "check whether the model exists remotely") for m in spec.models],
                ],
                allow_cancel=True,
            )
            if choice is None:
                return
            target_model = choice if isinstance(choice, ModelSpec) else None

        status_info(f"validating '{name}' ({spec.gateway})...")
        try:
            ok = ProviderConfigBuilder.validate(spec, model=target_model)
        except Exception as error:
            status_err(f"validation failed: {error}")
            return
        if ok:
            label = target_model.format() if target_model else name
            status_ok(f"validated: {label}")
        else:
            status_warn(f"provider reachable, but model '{target_model.name}' was not found on remote /models")

    def _delete_provider(self, builder: AgentConfigBuilder, providers: dict[str, ProviderSpec], name: str) -> bool:
        current_default = builder.provider.model()
        patch: dict = {"provider_config": {name: None}}
        if current_default is not None and builder.provider.provider() == providers[name]:
            status_warn(f"default_model ({current_default.format()}) currently references provider '{name}'")
            if not prompt_confirm(f"Delete '{name}' AND clear default_model?", default=False):
                return False
        else:
            if not prompt_confirm(f"Delete provider '{name}'?", default=False):
                return False

        return self.apply_patch(builder, providers, patch) is not None

    # ── Defaults CRUD ─────────────────────────────────────────────────────────

    def flow_defaults(self) -> None:
        while True:
            builder, providers, doc, load_err = self.load()
            if load_err:
                status_err(load_err)
                return

            effective_harness = builder.harness.name() if builder else "native"
            model = builder.provider.model() if builder else None
            harness_text = effective_harness if builder else THEME.muted("null (native)")
            options_text = json.dumps(builder.harness.options(), ensure_ascii=False) if builder else THEME.muted("null")

            render_panel(
                "Global Defaults",
                [
                    ("default_harness", harness_text),
                    ("default_model", model.format() if model is not None else THEME.muted("null")),
                    ("default_options", options_text),
                ],
            )

            choice = select_one(
                "Manage defaults",
                [
                    Option("harness", "Set / clear default_harness", f"effective: {effective_harness}", shortcut="1"),
                    Option("model", "Set / clear default_model", model.format() if model else "none", shortcut="2"),
                    Option("options", "Set / clear default_options", "JSON object for active harness", shortcut="3"),
                    Option("back", "Back", "return to main menu", shortcut="q"),
                ],
                allow_cancel=True,
            )
            if choice is None or choice == "back":
                return
            if choice == "harness":
                self._set_default_harness(builder, providers, effective_harness)
            elif choice == "model":
                self._set_default_model(builder, providers)
            elif choice == "options":
                self._set_default_options(builder, providers, doc)

    def _set_default_harness(
        self, builder: AgentConfigBuilder | None, providers: dict[str, ProviderSpec], current_effective: str,
    ) -> None:
        factories = discover_harness_factories()
        options = [
            Option(
                f.name,
                f.name,
                "(current)" if f.name == current_effective else (f.validate.__doc__ or "").splitlines()[0].strip(),
            )
            for f in factories
        ]
        options.append(Option("__null__", "Use native", "set the effective default harness to native"))

        picked = select_one("Select default_harness", options, allow_cancel=True)
        if picked is None:
            return
        new_value = None if picked == "__null__" else str(picked)
        next_effective = "native" if new_value is None else new_value
        if next_effective != current_effective:
            status_info(f"switching effective harness ({current_effective} -> {next_effective}) will clear incompatible default_options")
        self.apply_patch(builder, providers, {"default_harness": new_value})

    def _set_default_model(self, builder: AgentConfigBuilder | None, providers: dict[str, ProviderSpec]) -> None:
        declared_models: list[ModelSpec] = [m for spec in providers.values() for m in spec.models]

        source = select_one(
            "Choose default_model source",
            [
                Option("declared", "Pick from configured provider models", f"{len(declared_models)} available", shortcut="1", disabled=not declared_models),
                Option("fetch", "Fetch live from a configured provider (/models)", f"{len(providers)} provider(s)", shortcut="2", disabled=not providers),
                Option("factory", "Query active harness catalog", f"factory: {(builder.harness.name() if builder else 'native')}", shortcut="3"),
                Option("manual", "Enter ModelSpec manually", "for a configured provider", shortcut="4", disabled=not providers),
                Option("clear", "Clear default_model (set to null)", "unset global default model", shortcut="5"),
            ],
            allow_cancel=True,
        )
        if source is None:
            return
        if source == "clear":
            self.apply_patch(builder, providers, {"default_model": None})
            return

        chosen: ModelSpec | None = None
        if source == "declared":
            picked = select_one(
                "Select model",
                [
                    Option(m, m.format(), f"{m.api_format.value} · efforts={','.join(m.efforts) or '-'}")
                    for m in declared_models
                ],
                allow_cancel=True,
            )
            chosen = picked if isinstance(picked, ModelSpec) else None
        elif source == "fetch":
            prov_name = select_one(
                "Select provider",
                [Option(k, k, f"{v.api_format.value} · {v.gateway}") for k, v in providers.items()],
                allow_cancel=True,
            )
            if not isinstance(prov_name, str):
                return
            spec = providers[prov_name]
            fetched = self._fetch_provider_models(prov_name, spec.api_format, spec.gateway, spec.api_key, spec.headers)
            if not fetched:
                return
            picked = select_one(
                "Select fetched model",
                [Option(m, m.name, f"{m.api_format.value} · efforts={','.join(m.efforts) or '-'}") for m in fetched],
                allow_cancel=True,
            )
            chosen = picked if isinstance(picked, ModelSpec) else None
        elif source == "factory":
            active_builder = builder or AgentConfigBuilder()
            try:
                matches = [f for f in discover_harness_factories() if f.name == active_builder.harness.name()]
                if len(matches) != 1:
                    raise ValueError(f"Expected one exported HarnessFactory for {active_builder.harness.name()!r}; found {len(matches)}")
                factory = matches[0]
                status_info(f"querying {factory.name} catalog...")
                catalog = factory.getProvidedModelList()
            except Exception as error:
                status_err(f"failed to query harness catalog: {error}")
                return
            if not catalog:
                status_warn(f"harness '{factory.name}' provides no built-in model catalog")
                return
            picked = select_one(
                f"Select model from {factory.name}",
                [
                    Option(m, m.format(), f"{m.api_format.value} · efforts={','.join(m.efforts) or '-'}")
                    for m in catalog
                ],
                allow_cancel=True,
            )
            chosen = picked if isinstance(picked, ModelSpec) else None
        elif source == "manual":
            prov_name = select_one(
                "Select provider",
                [Option(k, k, f"{v.api_format.value} · {v.gateway}") for k, v in providers.items()],
                allow_cancel=True,
            )
            if not isinstance(prov_name, str):
                return
            spec = providers[prov_name]
            chosen = self._prompt_model_spec(prov_name, spec.api_format)

        if chosen is None:
            return

        if chosen.efforts:
            effort_choice = select_one(
                f"Select reasoning effort for {chosen.name}",
                [
                    Option("__none__", "None (provider/model default)", ""),
                    *[Option(eff, eff, "") for eff in chosen.efforts],
                ],
                allow_cancel=True,
            )
            if effort_choice is None:
                return
            chosen = chosen.selectEffort(None if effort_choice == "__none__" else str(effort_choice))

        self.apply_patch(builder, providers, {"default_model": chosen}, native_model=source == "factory")

    def _set_default_options(
        self, builder: AgentConfigBuilder | None, providers: dict[str, ProviderSpec], doc: dict | None,
    ) -> None:
        active = builder or AgentConfigBuilder()
        try:
            matches = [f for f in discover_harness_factories() if f.name == active.harness.name()]
            if len(matches) != 1:
                raise ValueError(f"Expected one exported HarnessFactory for {active.harness.name()!r}; found {len(matches)}")
            factory = matches[0]
            if factory.validate.__doc__:
                print()
                print(THEME.bold(f"Harness '{factory.name}' configuration notes:"))
                for line in inspect.cleandoc(factory.validate.__doc__).splitlines():
                    print(f"  {THEME.muted(line)}")
        except Exception:
            pass

        current = doc.get("default_options") if isinstance(doc, dict) else None
        changed, value = edit_json_object("default_options", current if isinstance(current, dict) else None)
        if not changed:
            return
        if value is not None:
            try:
                HarnessConfig(active.harness.name(), value)
            except ValueError as error:
                status_err(f"invalid options: {error}")
                return
        self.apply_patch(builder, providers, {"default_options": value})

    # ── Validate & Preview ────────────────────────────────────────────────────

    def cmd_validate(self) -> int:
        builder, _, _, load_err = self.load()
        if load_err:
            status_err(f"failed to load config: {load_err}")
            return 1
        if builder is None:
            status_err(f"configuration file does not exist: {self.config_file}")
            return 1
        try:
            builder.validate()
        except Exception as error:
            status_err(f"validation failed: {error}")
            return 1
        status_ok(
            f"configuration is valid (harness={builder.harness.name()}, "
            f"model={builder.provider.model().format() if builder.provider.model() else 'none'})"
        )
        return 0

    def cmd_show(self) -> int:
        builder, providers, doc, load_err = self.load()
        self.render_dashboard(builder, providers, load_err)
        if load_err:
            return 1
        if doc is not None:
            print()
            print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0

    def run_interactive(self) -> int:
        while True:
            builder, providers, doc, load_err = self.load()
            self.render_dashboard(builder, providers, load_err)

            options: list[Option] = []
            if load_err:
                options.append(Option("refresh", "Refresh", "reload config.json", shortcut="r"))
                options.append(Option("quit", "Quit", "", shortcut="q"))
            else:
                if builder is None:
                    options.append(Option("init", "Initialize config.json", "create an empty config.json", shortcut="0"))
                options.extend([
                    Option("providers", "Providers", "create / edit / validate / delete providers & models", shortcut="1"),
                    Option("defaults", "Defaults", "set or clear default_harness, default_model, default_options", shortcut="2"),
                    Option("validate", "Validate", "run AgentConfigBuilder.validate() against active harness", shortcut="3"),
                    Option("json", "View JSON", "display sanitized config.json (API keys masked)", shortcut="4"),
                    Option("refresh", "Refresh", "reload from disk", shortcut="r"),
                    Option("quit", "Quit", "exit config manager", shortcut="q"),
                ])

            choice = select_one("Select an action", options, allow_cancel=True)
            if choice is None or choice == "quit":
                return 0
            if choice == "refresh":
                continue
            if choice == "init":
                self.ensure_initialized()
            elif choice == "providers":
                self.flow_providers()
            elif choice == "defaults":
                self.flow_defaults()
            elif choice == "validate":
                self.cmd_validate()
                pause()
            elif choice == "json":
                if doc is None:
                    status_warn("config.json has not been created yet")
                else:
                    print()
                    print(json.dumps(doc, ensure_ascii=False, indent=2))
                pause()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/config.py",
        description="Interactive & CLI configuration manager for ~/.agents/agentrig/config.json.",
    )
    parser.add_argument("--root", default=None, help="Override config directory (default: ~/.agents/agentrig)")
    parser.add_argument("--python", default=None, help="Re-exec with the specified Python 3.11+ interpreter")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-i", "--interactive", action="store_true", help="Force interactive menu mode")
    group.add_argument("--show", action="store_true", help="Print sanitized configuration summary and JSON")
    group.add_argument("--validate", action="store_true", help="Validate current configuration and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.root is not None and not args.root.strip():
        parser.error("--root must not be empty or whitespace")
    manager = ConfigManager(Path(args.root) if args.root is not None else None)

    try:
        if args.show:
            return manager.cmd_show()
        if args.validate:
            return manager.cmd_validate()
        if args.interactive or is_interactive_tty():
            return manager.run_interactive()
        parser.print_help()
        return 1
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
