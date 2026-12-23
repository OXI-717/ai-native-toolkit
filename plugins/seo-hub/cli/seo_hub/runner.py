from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from typing import Any

from seo_hub.adapters.observer import ObserverAdapter
from seo_hub.errors import SeoHubError
from seo_hub.modes import mode_plan
from seo_hub.registry import Project, Registry
from seo_hub.run_models import RunManifest, aggregate_run_state, new_run_id, utc_now
from seo_hub.secrets import load_secret_env, redact_json
from seo_hub.store import RunStore, StoreError

PROVIDER_ENV_NAMES = frozenset({
    "ELMO_SESSION_COOKIE", "ELMO_API_KEY", "OPENSEO_API_KEY",
    "OPENSEO_ACCESS_CLIENT_ID", "OPENSEO_ACCESS_CLIENT_SECRET",
})


class HubRunner:
    def __init__(
        self,
        *,
        registry: Registry,
        store: RunStore | None = None,
        observer: ObserverAdapter | None = None,
        elmo: Any | None = None,
        openseo: Any | None = None,
    ) -> None:
        self.registry = registry
        self.store = store or RunStore(registry.data_dir)
        self.observer = observer or ObserverAdapter()
        self.elmo = elmo
        self.openseo = openseo

    async def run(self, *, project_id: str, mode: str, idempotency_key: str | None = None) -> RunManifest:
        project = self._project(project_id)
        plan = mode_plan(mode)
        now = utc_now()
        run_id = idempotency_key if idempotency_key and idempotency_key.startswith("run_") else new_run_id()
        if idempotency_key:
            existing = self._idempotent_manifest(project.id, idempotency_key, run_id)
            if existing is not None:
                return existing
        manifest = RunManifest(
            run_id=run_id,
            project_id=project.id,
            mode=mode,
            state="queued",
            created_at=now,
            updated_at=now,
        )
        with self.store.project_lock(project.id):
            if idempotency_key:
                existing = self._idempotent_manifest(project.id, idempotency_key, run_id)
                if existing is not None:
                    return existing
            self.store.save_manifest(manifest)
            if idempotency_key and not idempotency_key.startswith("run_"):
                self.store.save_idempotent_run_id(project.id, idempotency_key, manifest.run_id)
            manifest = manifest.with_state("running")
            self.store.save_manifest(manifest)
            output_dir = self.store.run_dir(project.id, manifest.run_id) / "observer"
            output_dir.mkdir(parents=True, exist_ok=True)
            end = datetime.now(UTC).date()
            start = end - timedelta(days=30)
            if plan.import_elmo:
                credentials = {}
                if project.elmo_base_url is None or project.elmo_brand_id is None:
                    from seo_hub.adapters.base import AdapterResult

                    result = AdapterResult(
                        name="elmo.ai_visibility", status="skipped", quality="missing",
                        source_status={"configured": False,
                                       "reason": "elmo_base_url and elmo_brand_id are not set in the registry"},
                    )
                else:
                    try:
                        credentials = self._provider_env(project)
                        elmo = self.elmo or self._elmo(project.elmo_base_url, credentials)
                        result = await elmo.read_ai_visibility(
                            brand_id=project.elmo_brand_id,
                            window_start=start.isoformat(),
                            window_end=end.isoformat(),
                            locale="",
                        )
                    except Exception as exc:  # noqa: BLE001 - isolate provider failures from other sources
                        from seo_hub.adapters.base import AdapterResult

                        result = AdapterResult(
                            name="elmo.ai_visibility", status="failed", quality="missing",
                            error={"code": getattr(exc, "code", "ADAPTER_ERROR"),
                                   "message": "Elmo import failed; check native service, project ID and credentials."},
                        )
                manifest = manifest.with_source(self._redact_result(result, credentials).to_source_status(), state="running")
                self.store.save_manifest(manifest)
            if plan.import_openseo:
                credentials = {}
                if project.openseo_mcp_url is None or project.openseo_project_id is None:
                    from seo_hub.adapters.base import AdapterResult

                    result = AdapterResult(
                        name="openseo.evidence", status="skipped", quality="missing",
                        source_status={"configured": False,
                                       "reason": "openseo_mcp_url and openseo_project_id are not set in the registry"},
                    )
                else:
                    try:
                        credentials = self._provider_env(project)
                        openseo = self.openseo or self._openseo(project.openseo_mcp_url, credentials)
                        evidence = await openseo.collect_project_evidence(
                            project_id=project.openseo_project_id,
                            rank_tracker_id=project.openseo_rank_tracker_id,
                            window={"start": start.isoformat(), "end": end.isoformat(), "timezone": "UTC"},
                        )
                        from seo_hub.adapters.base import AdapterResult

                        result = AdapterResult(
                            name="openseo.evidence",
                            status="succeeded",
                            quality=evidence.get("quality", "partial"),
                            source_status=evidence,
                        )
                    except Exception as exc:  # noqa: BLE001 - isolate provider failures from other sources
                        from seo_hub.adapters.base import AdapterResult

                        result = AdapterResult(
                            name="openseo.evidence",
                            status="failed",
                            quality="missing",
                            error={"code": getattr(exc, "code", "ADAPTER_ERROR"),
                                   "message": "OpenSEO import failed; check native service, project ID and credentials."},
                        )
                manifest = manifest.with_source(self._redact_result(result, credentials).to_source_status(), state="running")
                self.store.save_manifest(manifest)
            for command in plan.observer_commands:
                if project.observer_config is None:
                    from seo_hub.adapters.base import AdapterResult

                    result = AdapterResult(
                        name=f"observer.{command}",
                        status="skipped",
                        quality="missing",
                        source_status={"configured": False,
                                       "reason": "observer_config is not set in the registry"},
                    )
                    manifest = manifest.with_source(result.to_source_status(), state="running")
                    self.store.save_manifest(manifest)
                    continue
                try:
                    result = await self.observer.read(
                        command,
                        config=project.observer_config,
                        output_dir=output_dir,
                    )
                except SeoHubError as exc:  # adapter failures are source failures, not run crashes
                    from seo_hub.adapters.base import AdapterResult

                    result = AdapterResult(
                        name=f"observer.{command}",
                        status="failed",
                        quality="missing",
                        error={"code": exc.code, "message": exc.message, "details": exc.details},
                    )
                except Exception as exc:  # noqa: BLE001 - isolate provider failures from other sources
                    from seo_hub.adapters.base import AdapterResult

                    result = AdapterResult(
                        name=f"observer.{command}",
                        status="failed",
                        quality="missing",
                        error={"code": "ADAPTER_ERROR", "message": str(exc)},
                    )
                manifest = manifest.with_source(result.to_source_status(), state="running")
                self.store.save_manifest(manifest)
            manifest = manifest.with_state(aggregate_run_state(manifest.sources))
            self.store.save_manifest(manifest)
            return manifest

    def _provider_env(self, project: Project):
        secret_path = project.provider_credentials_env_file
        return load_secret_env(
            secret_path, allowed_names=PROVIDER_ENV_NAMES,
            allowed_root=self.registry.path.parent.parent,
        ) if secret_path else {}

    @staticmethod
    def _elmo(base_url: str, env: dict[str, str]):
        from seo_hub.adapters.elmo import ElmoAdapter

        return ElmoAdapter(
            base_url=base_url,
            session_cookie=env.get("ELMO_SESSION_COOKIE", ""),
            credential_value=env.get("ELMO_API_KEY", ""),
        )

    @staticmethod
    def _openseo(mcp_url: str, env: dict[str, str]):
        from seo_hub.adapters.openseo import OpenSEOAdapter

        return OpenSEOAdapter(
            mcp_url=mcp_url,
            access_client_id=env.get("OPENSEO_ACCESS_CLIENT_ID", ""),
            access_client_secret=env.get("OPENSEO_ACCESS_CLIENT_SECRET", ""),
            api_key=env.get("OPENSEO_API_KEY", ""),
        )

    def _redact_result(self, result, credentials: dict[str, str]):
        values = dict(credentials)
        try:
            cookie = SimpleCookie()
            cookie.load(values.get("ELMO_SESSION_COOKIE", ""))
            values.update({f"cookie:{name}": morsel.value for name, morsel in cookie.items()})
        except CookieError:
            pass
        return replace(result, source_status=redact_json(result.source_status, values),
                       error=redact_json(result.error, values),
                       command=redact_json(result.command, values))

    def _idempotent_manifest(self, project_id: str, idempotency_key: str, run_id: str) -> RunManifest | None:
        try:
            if idempotency_key.startswith("run_"):
                return self.store.load_manifest(project_id, run_id)
            existing_run_id = self.store.load_idempotent_run_id(project_id, idempotency_key)
            return self.store.load_manifest(project_id, existing_run_id)
        except StoreError:
            return None

    def _project(self, project_id: str) -> Project:
        for project in self.registry.projects:
            if project.id == project_id:
                return project
        raise ValueError(f"unknown project: {project_id}")
