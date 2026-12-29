from fastapi import APIRouter, Depends

from app.api.deps import (
    CurrentPrincipal,
    CurrentUser,
    SessionDep,
    ensure_scenario_in_scope,
    require_any_permission,
    require_permission,
)
from app.schemas import (
    AppCreate,
    AppList,
    AppOut,
    AppUpdate,
    ScenarioAppBindRequest,
    ScenarioAppList,
    ScenarioAppOut,
    ScenarioAppToggleRequest,
)
from app.services.apps import AppService, ScenarioAppService

router = APIRouter(tags=["apps"])

APP_VIEW = ("app:view", "agent:view")


def _binding_out(binding, app) -> ScenarioAppOut:
    return ScenarioAppOut(
        id=binding.id,
        scenario_id=binding.scenario_id,
        app_id=binding.app_id,
        name=app.name,
        description=app.description,
        tool_count=len(app.tool_ids_list()),
        is_enabled=binding.is_enabled,
        sort=binding.sort,
    )


@router.get(
    "/apps",
    response_model=AppList,
    dependencies=[Depends(require_any_permission(*APP_VIEW))],
)
async def list_apps(session: SessionDep, _user: CurrentUser, keyword: str = "") -> AppList:
    apps = await AppService(session).list(keyword=keyword)
    items = [AppOut.model_validate(app) for app in apps]
    return AppList(items=items, total=len(items))


@router.post(
    "/apps",
    response_model=AppOut,
    dependencies=[Depends(require_permission("app:manage"))],
)
async def create_app(
    payload: AppCreate, session: SessionDep, _user: CurrentUser
) -> AppOut:
    app = await AppService(session).create(payload.model_dump())
    await session.commit()
    return AppOut.model_validate(app)


@router.put(
    "/apps/{app_id}",
    response_model=AppOut,
    dependencies=[Depends(require_permission("app:manage"))],
)
async def update_app(
    app_id: str, payload: AppUpdate, session: SessionDep, _user: CurrentUser
) -> AppOut:
    app = await AppService(session).update(
        app_id, payload.model_dump(exclude_unset=True)
    )
    await session.commit()
    return AppOut.model_validate(app)


@router.delete(
    "/apps/{app_id}",
    dependencies=[Depends(require_permission("app:manage"))],
)
async def delete_app(
    app_id: str, session: SessionDep, _user: CurrentUser
) -> dict[str, bool]:
    service = ScenarioAppService(session)
    await service.remove_app_everywhere(app_id)
    await AppService(session).delete(app_id)
    await session.commit()
    return {"ok": True}


@router.get(
    "/scenarios/{scenario_id}/apps",
    response_model=ScenarioAppList,
    dependencies=[Depends(require_any_permission(*APP_VIEW))],
)
async def list_scenario_apps(
    scenario_id: str, session: SessionDep, principal: CurrentPrincipal
) -> ScenarioAppList:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    rows = await ScenarioAppService(session).list_bindings(scenario_id)
    return ScenarioAppList(items=[_binding_out(binding, app) for binding, app in rows])


@router.post(
    "/scenarios/{scenario_id}/apps",
    response_model=ScenarioAppOut,
    dependencies=[
        Depends(require_permission("agent:manage")),
        Depends(require_any_permission(*APP_VIEW)),
    ],
)
async def install_scenario_app(
    scenario_id: str,
    payload: ScenarioAppBindRequest,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> ScenarioAppOut:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    binding = await ScenarioAppService(session).install(
        scenario_id, payload.app_id, sort=payload.sort
    )
    app = await AppService(session).get(payload.app_id)
    await session.commit()
    return _binding_out(binding, app)


@router.patch(
    "/scenarios/{scenario_id}/apps/{app_id}",
    response_model=ScenarioAppOut,
    dependencies=[
        Depends(require_permission("agent:manage")),
        Depends(require_any_permission(*APP_VIEW)),
    ],
)
async def toggle_scenario_app(
    scenario_id: str,
    app_id: str,
    payload: ScenarioAppToggleRequest,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> ScenarioAppOut:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    binding = await ScenarioAppService(session).set_enabled(
        scenario_id, app_id, payload.is_enabled
    )
    app = await AppService(session).get(app_id)
    await session.commit()
    return _binding_out(binding, app)


@router.delete(
    "/scenarios/{scenario_id}/apps/{app_id}",
    dependencies=[
        Depends(require_permission("agent:manage")),
        Depends(require_any_permission(*APP_VIEW)),
    ],
)
async def uninstall_scenario_app(
    scenario_id: str,
    app_id: str,
    session: SessionDep,
    principal: CurrentPrincipal,
) -> dict[str, bool]:
    await ensure_scenario_in_scope(session, principal, scenario_id)
    await ScenarioAppService(session).uninstall(scenario_id, app_id)
    await session.commit()
    return {"ok": True}
