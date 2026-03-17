"""
实盘运行主入口 - 强化健壮版
1. 自动重连机制 (Auto-Reconnect)
2. 守护进程心跳 (Heartbeat Monitoring)
3. 异常捕获与微信报警
4. 日志自动清理
5. 优雅退出机制 (Graceful Shutdown)
"""
import time
import os
import glob
import threading
import signal
import sys
import msvcrt
from datetime import datetime, timedelta
from gm.api import run, set_token, set_account_id, MODE_LIVE, MODE_BACKTEST, ADJUST_PREV, subscribe, schedule, history
from config import config, logger, validate_env
from core.strategy import algo, on_bar, on_backtest_finished
from core.portfolio import RollingPortfolioManager
from core.risk import RiskController
from core.notify import EnterpriseWeChat, EmailNotifier
from core.account import get_account

import pandas as pd

# === 心跳监控配置 ===
HEARTBEAT_INTERVAL_HOURS = 4  # 每4小时发送一次心跳
LOG_RETENTION_DAYS = 7        # 日志保留天数

# 全局心跳线程控制
_heartbeat_stop_event = threading.Event()

# === 优雅退出机制 ===
# 全局状态管理对象（用于信号处理器）
_global_rpm = None
_global_wechat = None
_shutdown_requested = False

def _heartbeat_loop():
    """
    后台心跳线程 - 定期报告存活状态
    """
    wechat = EnterpriseWeChat()
    interval_seconds = HEARTBEAT_INTERVAL_HOURS * 3600
    
    while not _heartbeat_stop_event.is_set():
        try:
            # 等待指定时间或收到停止信号
            if _heartbeat_stop_event.wait(timeout=interval_seconds):
                break  # 收到停止信号
            
            # 发送心跳
            now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            msg = f"💓 心跳报告 ({now})\n✅ 策略正常运行中\n账号: {config.ACCOUNT_ID[-6:]}\n方案: {config.WEIGHT_SCHEME}"
            wechat.send_text(msg)
            logger.info(f"💓 Heartbeat sent at {now}")
            
        except Exception as e:
            logger.warning(f"Heartbeat error: {e}")

def _cleanup_old_logs():
    """
    清理过期日志文件
    """
    try:
        log_dir = config.LOG_DIR
        if not os.path.exists(log_dir):
            return
            
        cutoff_date = datetime.now() - timedelta(days=LOG_RETENTION_DAYS)
        pattern = os.path.join(log_dir, "strategy_*.log")
        
        for log_file in glob.glob(pattern):
            try:
                # 从文件名提取日期 (strategy_20260207.log 或 strategy_20260207_equal.log)
                basename = os.path.basename(log_file)
                import re
                m = re.search(r'strategy_(\d{8})', basename)
                if not m:
                    continue
                date_str = m.group(1)
                file_date = datetime.strptime(date_str, "%Y%m%d")
                
                if file_date < cutoff_date:
                    os.remove(log_file)
                    logger.info(f"🗑️ Removed old log: {basename}")
            except Exception as e:
                pass  # 跳过无法解析的文件
                
    except Exception as e:
        logger.warning(f"Log cleanup error: {e}")

def _start_heartbeat():
    """启动心跳监控线程"""
    _heartbeat_stop_event.clear()
    thread = threading.Thread(target=_heartbeat_loop, daemon=True, name="Heartbeat")
    thread.start()
    logger.info("💓 Heartbeat monitor started")
    return thread

def _stop_heartbeat():
    """停止心跳监控线程"""
    _heartbeat_stop_event.set()
    logger.info("💓 Heartbeat monitor stopped")

def _graceful_shutdown(signum, frame):
    """
    优雅退出信号处理器
    捕获 Ctrl+C (SIGINT) 和 kill (SIGTERM) 信号
    """
    global _shutdown_requested

    if _shutdown_requested:
        logger.warning("⚠️ 已收到退出信号，强制退出...")
        sys.exit(1)

    _shutdown_requested = True
    signal_name = signal.Signals(signum).name
    logger.warning(f"⚠️ 收到信号 {signal_name} ({signum})，正在安全退出...")

    try:
        # 1. 停止心跳线程
        _stop_heartbeat()

        # 2. 保存状态（如果可用）
        if _global_rpm and _global_rpm.initialized:
            try:
                logger.info("📝 正在保存状态...")
                _global_rpm.save_state()
                logger.info("✅ 状态已保存")
            except Exception as save_err:
                logger.error(f"❌ 状态保存失败: {save_err}")
                logger.warning("⚠️ 退出时状态未保存，重启后将从上次成功保存的状态恢复")

        # 3. 发送通知（如果可用）
        if _global_wechat:
            try:
                _global_wechat.send_text(
                    f"⚠️ 策略被手动中断\n"
                    f"方案: {config.WEIGHT_SCHEME}\n"
                    f"信号: {signal_name}\n"
                    f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                )
            except Exception as e:
                logger.warning(f"⚠️ 微信通知失败: {e}")

        logger.info("✅ 安全退出完成")

    except Exception as e:
        logger.error(f"❌ 退出时发生错误: {e}")
        import traceback
        logger.error(traceback.format_exc())
    finally:
        sys.exit(0)

def _load_gateway_data(context):
    """
    预加载行情数据 (实盘必备)
    """
    from gm.api import history
    # 预加载 400 天数据以计算长周期均线/RSI
    start_dt = (datetime.now() - timedelta(days=400)).strftime('%Y-%m-%d %H:%M:%S')
    end_dt = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    sym_str = ",".join(context.whitelist)
    
    logger.info(f"⏳ Pre-loading market data for {len(context.whitelist)} symbols...")
    
    hd = history(
        symbol=sym_str, frequency='1d', start_time=start_dt, end_time=end_dt,
        fields='symbol,close,eob', fill_missing='last', adjust=ADJUST_PREV, df=True
    )
    hd['eob'] = pd.to_datetime(hd['eob']).dt.tz_localize(None)
    context.prices_df = hd.pivot(index='eob', columns='symbol', values='close').ffill()
    
    # 加载基准数据用于 Regime 计算
    bm_data = history(
        symbol=config.MACRO_BENCHMARK, frequency='1d', start_time=start_dt, end_time=end_dt,
        fields='close,eob', fill_missing='last', adjust=ADJUST_PREV, df=True
    )
    bm_data['eob'] = pd.to_datetime(bm_data['eob']).dt.tz_localize(None)
    context.benchmark_df = bm_data.set_index('eob')['close']
    
    logger.info(f"✅ Data Gateway: Loaded {len(context.prices_df)} days.")

def init_backtest(context):
    """
    回测模式初始化 - 简化版
    回测时 GM 框架会自动提供数据，不需要预加载
    """
    # 1. 加载白名单
    df_excel = pd.read_excel(config.WHITELIST_FILE)
    df_excel.columns = df_excel.columns.str.strip()
    df_excel = df_excel.rename(columns={'symbol':'etf_code', 'sec_name':'etf_name', 'name_cleaned':'theme'})
    context.whitelist = set(df_excel['etf_code'])
    context.theme_map = df_excel.set_index('etf_code')['theme'].to_dict()
    context.name_map = df_excel.set_index('etf_code')['etf_name'].to_dict()
    
    # 2. 组件组装
    context.rpm = RollingPortfolioManager()
    context.rpm.load_state()
    context.risk_controller = RiskController()
    context.wechat = EnterpriseWeChat()
    context.mailer = EmailNotifier()

    # 3. 初始参数
    context.mode = MODE_BACKTEST
    context.account_id = config.ACCOUNT_ID
    context.risk_scaler = 1.0
    context.market_state = 'SAFE'
    context.br_history = []
    context.BR_CAUTION_IN, context.BR_CAUTION_OUT = 0.40, 0.30
    context.BR_DANGER_IN, context.BR_DANGER_OUT, context.BR_PRE_DANGER = 0.60, 0.50, 0.55
    
    # 4. 初始化空的价格数据框，会在第一次 algo 调用时填充
    context.prices_df = pd.DataFrame()
    context.benchmark_df = pd.Series(dtype=float)
    context._backtest_data_loaded = False  # 标记数据是否已加载
    
    # 5. 订阅行情
    subscribe(symbols=list(context.whitelist), frequency='1d')
    
    # 6. 注册每日调仓
    schedule(schedule_func=algo, date_rule='1d', time_rule=config.EXEC_TIME)
    logger.info(f"⏰ Scheduled execution at {config.EXEC_TIME}")
    
    logger.info(f"🚀 Backtest Strategy Initialized.")


def init(context):
    """
    实盘资源初始化
    """
    # 判断运行模式
    gm_mode = os.environ.get('GM_MODE', 'LIVE').upper()
    
    if gm_mode == 'BACKTEST':
        init_backtest(context)
        return
    
    # === 以下是实盘初始化逻辑 ===
    # 1. 加载白名单
    df_excel = pd.read_excel(config.WHITELIST_FILE)
    df_excel.columns = df_excel.columns.str.strip()
    df_excel = df_excel.rename(columns={'symbol':'etf_code', 'sec_name':'etf_name', 'name_cleaned':'theme'})
    context.whitelist = set(df_excel['etf_code'])
    context.theme_map = df_excel.set_index('etf_code')['theme'].to_dict()
    context.name_map = df_excel.set_index('etf_code')['etf_name'].to_dict()
    
    # 2. 组件组装
    context.rpm = RollingPortfolioManager()
    context.rpm.load_state()
    context.risk_controller = RiskController()
    context.wechat = EnterpriseWeChat()
    context.mailer = EmailNotifier()

    # 2.5. 保存全局引用（用于信号处理器）
    global _global_rpm, _global_wechat
    _global_rpm = context.rpm
    _global_wechat = context.wechat
    
    # 3. 初始参数
    context.mode = MODE_LIVE
    context.account_id = config.ACCOUNT_ID
    set_account_id(config.ACCOUNT_ID)  # 确保 GM C 层下单使用等权账户，避免 1020 无效 ACCOUNT_ID
    context.risk_scaler = 1.0
    context.market_state = 'SAFE'
    context.br_history = []
    context.BR_CAUTION_IN, context.BR_CAUTION_OUT = 0.40, 0.30
    context.BR_DANGER_IN, context.BR_DANGER_OUT, context.BR_PRE_DANGER = 0.60, 0.50, 0.55
    
    # 3.5. 验证账户可访问性（提前检查，带默认账户 fallback）
    try:
        logger.info(f"🔍 Verifying account access: {context.account_id}")
        test_acc = get_account(context)
        if test_acc:
            nav = test_acc.cash.nav if hasattr(test_acc, 'cash') and hasattr(test_acc.cash, 'nav') else 0.0
            cash_available = test_acc.cash.available if hasattr(test_acc, 'cash') and hasattr(test_acc.cash, 'available') else 0.0
            logger.info(f"✅ Account verified: {context.account_id[-8:]} | NAV: {nav:,.2f} | Available: {cash_available:,.2f}")
        else:
            logger.error(f"❌ Account verification failed: {context.account_id}")
            logger.error("   Account object is None. Possible reasons:")
            logger.error("   1. Account ID does not exist in GM platform")
            logger.error("   2. Token does not have permission to access this account")
            logger.error("   3. Account is disabled or deleted")
            logger.warning("   Strategy will continue but may fail during initialization")
    except Exception as e:
        logger.error(f"❌ Account verification exception: {e}")
        logger.error(f"   Account ID: {context.account_id}")
        import traceback
        logger.error(f"   Traceback: {traceback.format_exc()}")
        logger.warning("   Strategy will continue but may fail during initialization")
    
    # 4. 数据网关
    _load_gateway_data(context)
    
    # 5. 订阅行情和注册定时任务
    subscribe(
        symbols=list(context.whitelist),
        frequency='60s'
    )
    
    # 6. 注册每日执行时间
    if config.EXEC_EVERY_10MIN:
        for t in ('10:00:00', '10:10:00','10:20:00', '10:30:00', '10:40:00', '10:50:00', '11:00:00', '11:10:00', '11:20:00','13:10:00', '13:20:00', '13:30:00', '13:40:00', '13:50:00', '14:00:00', '14:10:00', '14:20:00', '14:30:00', '14:40:00', '14:50:00', '14:55:00'):
            schedule(schedule_func=algo, date_rule='1d', time_rule=t)
        logger.info("⏰ Scheduled execution every 10 min: 14:00–14:55 (stress test)")
    else:
        schedule(schedule_func=algo, date_rule='1d', time_rule=config.EXEC_TIME)
        logger.info(f"⏰ Scheduled execution at {config.EXEC_TIME}")
    
    # 7. 回测/实盘参数逻辑初始化
    
    logger.info(f"🚀 Live Strategy Initialized. Account: {context.account_id}")
    exec_desc = "14:00起每10分钟" if config.EXEC_EVERY_10MIN else config.EXEC_TIME
    context.wechat.send_text(f"🚀 策略启动成功\n账号: {context.account_id[-6:]}\n模式: LIVE\n执行时间: {exec_desc}")

def run_backtest():
    """
    回测运行入口
    """
    if not config.GM_TOKEN:
        logger.error("❌ GM_TOKEN 未配置，无法运行回测")
        return
    
    set_token(config.GM_TOKEN)
    
    logger.info("=" * 60)
    logger.info("📊 启动回测模式...")
    logger.info(f"   回测区间: {config.START_DATE} ~ {config.END_DATE}")
    logger.info(f"   权重方案: {config.WEIGHT_SCHEME}")
    logger.info(f"   TOP_N: {config.TOP_N}")
    logger.info(f"   调仓周期: 每 {config.REBALANCE_PERIOD_T} 个交易日")
    logger.info("=" * 60)
    
    run(
        strategy_id=config.STRATEGY_ID,
        filename='main.py',
        mode=MODE_BACKTEST,
        token=config.GM_TOKEN,
        backtest_start_time=config.START_DATE,
        backtest_end_time=config.END_DATE,
        backtest_adjust=ADJUST_PREV,
        backtest_initial_cash=1000000,  # 初始资金100万
        backtest_commission_ratio=0.0001,  # 佣金万分之一
        backtest_slippage_ratio=0.0001,  # 滑点万分之一
    )


def run_strategy_safe():
    """
    带守护进程的运行逻辑
    - 进程互斥锁
    - 自动重连
    - 心跳监控
    - 日志清理
    - 优雅退出
    """
    # 检查是否为回测模式
    gm_mode = os.environ.get('GM_MODE', 'LIVE').upper()
    if gm_mode == 'BACKTEST':
        run_backtest()
        return
    
    # === 以下是实盘逻辑 ===
    if not validate_env():
        return

    # === 磁盘空间预检 ===
    import shutil
    disk_stat = shutil.disk_usage(config.BASE_DIR)
    min_space_mb = 500
    if disk_stat.free < min_space_mb * 1024 * 1024:
        logger.error(f"❌ 磁盘空间不足! 剩余: {disk_stat.free // (1024*1024)} MB (最低需要 {min_space_mb} MB)")
        return
    logger.info(f"💾 磁盘空间充足: {disk_stat.free // (1024*1024)} MB 可用")

    # === 进程互斥锁 ===
    lock_file_path = os.path.join(config.BASE_DIR, f"strategy{config.VERSION_SUFFIX}.lock")
    lock_fp = None
    try:
        lock_fp = open(lock_file_path, 'w')
        msvcrt.locking(lock_fp.fileno(), msvcrt.LK_NBLCK, 1)
        lock_fp.write(str(os.getpid()))
        lock_fp.flush()
        logger.info(f"🔒 进程锁已获取: {lock_file_path} (PID={os.getpid()})")
    except OSError:
        logger.error(f"❌ 同版本策略已在运行! 锁文件: {lock_file_path}")
        logger.error("   请先关闭已有实例再启动")
        if lock_fp:
            lock_fp.close()
        return

    # 注册信号处理器（优雅退出机制）
    signal.signal(signal.SIGINT, _graceful_shutdown)   # Ctrl+C
    signal.signal(signal.SIGTERM, _graceful_shutdown)  # kill 命令
    logger.info("✅ 信号处理器已注册 (SIGINT, SIGTERM)")

    set_token(config.GM_TOKEN)
    
    # 启动前清理旧日志
    _cleanup_old_logs()
    
    # 启动心跳监控线程
    heartbeat_thread = _start_heartbeat()
    
    # 获取调仓时间，如 14:55:00
    exec_h, exec_m, exec_s = map(int, config.EXEC_TIME.split(':'))

    retry_count = 0
    max_retries = 999 

    try:
        while retry_count < max_retries:
            try:
                # 连接前诊断信息
                if retry_count == 0:
                    logger.info("=" * 60)
                    logger.info("📡 准备连接 GM Cloud...")
                    logger.info(f"   策略 ID: {config.STRATEGY_ID}")
                    logger.info(f"   Token: {'已配置' if config.GM_TOKEN else '❌ 未配置'}")
                    logger.info(f"   Token 长度: {len(config.GM_TOKEN) if config.GM_TOKEN else 0}")
                    logger.info(f"   账户 ID: {config.ACCOUNT_ID}")
                    logger.info("=" * 60)
                else:
                    logger.info(f"📡 第 {retry_count} 次尝试连接 GM Cloud...")
                
                # 使用 schedule 模式或直接 run。实盘通常建议直接 run。
                run(
                    strategy_id=config.STRATEGY_ID,
                    filename='main.py',
                    mode=MODE_LIVE,
                    token=config.GM_TOKEN
                )
                
                # 如果 run 正常结束 (通常不会，除非手动停止)
                break

            except Exception as e:
                retry_count += 1
                error_str = str(e)
                error_msg = f"💥 系统崩溃! 错误详情: {error_str}"
                logger.error(error_msg)
                
                # 详细诊断信息
                logger.error("=" * 60)
                logger.error("🔍 错误诊断信息:")
                logger.error(f"   错误类型: {type(e).__name__}")
                
                # 解析错误信息
                if "1001" in error_str or "无法连接到终端服务" in error_str:
                    logger.error("   错误代码: 1001 - 无法连接到终端服务")
                    logger.error("   可能原因:")
                    logger.error("   1. 网络连接问题 - 检查网络是否正常，能否访问掘金服务器")
                    logger.error("   2. Token 无效或过期 - 检查 .env 中的 MY_QUANT_TGM_TOKEN 是否正确")
                    logger.error("   3. 策略 ID 不存在 - 检查策略是否在掘金平台创建")
                    logger.error("   4. 防火墙/代理阻止 - 检查防火墙设置或代理配置")
                    logger.error("   5. GM 服务器暂时不可用 - 可能是掘金服务器维护或故障")
                    logger.error("   建议操作:")
                    logger.error("   - 检查 .env 文件中的 MY_QUANT_TGM_TOKEN 是否正确")
                    logger.error("   - 尝试在浏览器访问掘金量化官网，确认网络正常")
                    logger.error("   - 检查是否有防火墙或代理软件阻止连接")
                    logger.error("   - 联系掘金技术支持确认服务器状态")
                
                # Token 诊断
                if not config.GM_TOKEN:
                    logger.error("   ⚠️ Token 未配置! 请在 .env 文件中设置 MY_QUANT_TGM_TOKEN")
                elif len(config.GM_TOKEN) < 20:
                    logger.error(f"   ⚠️ Token 长度异常 ({len(config.GM_TOKEN)} 字符)，可能不正确")
                
                logger.error(f"   重试次数: {retry_count}/{max_retries}")
                logger.error("=" * 60)
                
                # 尝试微信报警
                try:
                    msg = f"⚠️ 策略异常中断!\n方案: {config.WEIGHT_SCHEME}\n错误: {error_str[:100]}\n将在30秒后尝试第 {retry_count} 次自动重连..."
                    EnterpriseWeChat().send_text(msg)
                except:
                    pass
                
                # 如果连续失败多次，增加等待时间
                wait_time = 30 if retry_count <= 5 else 60
                logger.info(f"⏳ 等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
    finally:
        # 无论如何都停止心跳线程
        _stop_heartbeat()
        # 释放进程锁
        if lock_fp:
            try:
                msvcrt.locking(lock_fp.fileno(), msvcrt.LK_UNLCK, 1)
                lock_fp.close()
                os.remove(lock_file_path)
                logger.info(f"🔓 进程锁已释放: {lock_file_path}")
            except Exception:
                pass

if __name__ == '__main__':
    weight_label = "等权 (1:1:1:1)" if config.WEIGHT_SCHEME == 'EQUAL' else "冠军加权 (3:1:1:1)"
    print("=" * 50)
    print(f"  ETF 量化交易策略 - {weight_label}")
    print("=" * 50)
    print(f"  启动时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  账号: {config.ACCOUNT_ID[-6:]}")
    print(f"  权重方案: {config.WEIGHT_SCHEME}")
    print(f"  调仓时间: {config.EXEC_TIME}")
    print(f"  状态文件: {config.STATE_FILE}")
    print("=" * 50)
    print()
    
    # 启动策略
    run_strategy_safe()
