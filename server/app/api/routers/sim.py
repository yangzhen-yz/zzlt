"""Domain router: sim."""

from fastapi import APIRouter
from ..routes_state import *

router = APIRouter()

@router.get("/api/portfolio/guard", tags=["持仓"])
async def get_portfolio_guard(source: str = "sim", user: Dict = Depends(current_user)):
    """组合层三件套体检（P1-③，只读）。

    ① 总敞口硬上限 ② 同题材合并上限 ③ 组合回撤刹车。
    **只报违规与建议，不下单、不减仓、不改推送**（影子纪律：先记录后裁决）。
    source='sim' 读模拟盘，'real' 读实盘（实盘本地没有现金表 -> 敞口类闸门不可评）。
    复查修正（2026-12-27）：原接口无鉴权且接受任意 user_id（source=real 可读他人持仓），
    改为按当前登录用户查询，与同文件其余 5 个接口一致。
    """
    try:
        from services.portfolio.portfolio_guard import load_guard_snapshot
        plan = load_guard_snapshot(source=source, user_id=user.get('id'))
        return {"success": True, "data": plan}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {e}"}


@router.get("/api/sim/state", tags=["模拟交易"])
async def sim_state_api(user: Dict = Depends(current_user)):
    """获取模拟账户 + 持仓 + 待执行建议 + 审计日志"""
    try:
        from services.portfolio.trade_sim import get_sim_state
        return await get_sim_state(user['id'])
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"获取模拟账户失败: {str(error)}")


@router.post("/api/sim/generate", tags=["模拟交易"])
async def sim_generate_api(payload: Dict, user: Dict = Depends(current_user)):
    """从信号源生成建议订单。body: {sources:[...], symbols:[...]}"""
    try:
        from services.portfolio.trade_sim import generate_proposals
        from asyncio import wait_for as _wait_for
        sources = payload.get('sources') or ['tomorrow_plan', 'diagnosis', 'screener']
        symbols = payload.get('symbols') or None
        # 2026-11-03 修复：整体加 25s 硬超时兜底，超时返回 504 而非让前端干等/无限挂起。
        # 前端已放宽到 30s，这里更紧，保证后端先响应。
        return await _wait_for(
            generate_proposals(user['id'], sources, symbols), timeout=25)
    except TimeoutError:
        raise HTTPException(status_code=504, detail="生成耗时过长（已触发超时保护），请稍后重试")
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"生成建议失败: {str(error)}")


@router.post("/api/sim/execute", tags=["模拟交易"])
async def sim_execute_api(user: Dict = Depends(current_user)):
    """执行模拟成交（按实时价撮合 pending 建议，仅在模拟账户记账）"""
    try:
        from services.portfolio.trade_sim import execute_sim
        return await execute_sim(user['id'])
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"模拟成交失败: {str(error)}")


@router.post("/api/sim/sell", tags=["模拟交易"])
async def sim_sell_api(payload: Dict, user: Dict = Depends(current_user)):
    """模拟盘手动卖出（按实时价立即成交）。body: {symbol, qty?}；不传 qty = 全部"""
    try:
        from services.portfolio.trade_sim import manual_sell
        r = await manual_sell(user['id'], payload.get('symbol') or '', payload.get('qty'))
        if not r.get('success'):
            raise HTTPException(status_code=400, detail=r.get('message') or '卖出失败')
        return r
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"卖出失败: {str(error)}")


@router.post("/api/sim/reset", tags=["模拟交易"])
async def sim_reset_api(user: Dict = Depends(current_user)):
    """重置模拟账户（清空持仓/订单/现金回到初始）"""
    try:
        from services.portfolio.trade_sim import reset_sim
        return reset_sim(user['id'])
    except Exception as error:
        raise HTTPException(status_code=500, detail=f"重置失败: {str(error)}")

