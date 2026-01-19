"""
磁盘空间监控 Web 服务器
提供 Web 界面查看磁盘空间使用情况
"""

import sys
import os
import stat
import json
import subprocess
import urllib.parse
import shlex
import re
import psutil
import sqlite3
import uuid
from contextlib import contextmanager
from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Optional, Dict, Tuple
from datetime import datetime


app = FastAPI(title="魔搭模型下载面板", description="磁盘空间与模型下载管理控制台")

# 配置要监控的路径（在此处修改）
MONITOR_PATH = "/"  # Linux 路径，例如: "/", "/home", "/var/log"

# 配置模型列表目录路径（在此处修改）
MODEL_LIST_PATH = "/export/model/"  # Linux 路径，例如: "/home/models", "/var/models"

# 数据库文件路径（保存在脚本所在目录）
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(SCRIPT_DIR, "downloads.db")

# 任务队列管理（使用数据库）
current_task: Optional[Dict] = None

# 简单登录状态管理（内存中保存 token -> username）
active_tokens: Dict[str, str] = {}


class DiskInfo(BaseModel):
    """磁盘信息数据模型"""
    path: str
    device: str
    fstype: str
    total: int
    used: int
    free: int
    percent: float
    total_formatted: str
    used_formatted: str
    free_formatted: str
    status: str


class DiskListResponse(BaseModel):
    """磁盘列表响应模型"""
    platform: str
    timestamp: str
    disks: List[DiskInfo]


class FileItem(BaseModel):
    """文件/目录项数据模型"""
    name: str
    path: str
    is_directory: bool
    size: int
    size_formatted: str
    modified_time: str
    permissions: str


class DirectoryListResponse(BaseModel):
    """目录列表响应模型"""
    current_path: str
    parent_path: Optional[str]
    items: List[FileItem]
    timestamp: str


def format_bytes(bytes_value: int) -> str:
    """
    格式化字节数为可读格式
    
    Args:
        bytes_value: 字节数
        
    Returns:
        格式化后的字符串（如 "100 GB"）
    """
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes_value < 1024.0:
            return f"{bytes_value:.2f} {unit}"
        bytes_value /= 1024.0
    return f"{bytes_value:.2f} PB"


def get_status(percent: float, warning_threshold: float = 80.0, critical_threshold: float = 90.0) -> str:
    """
    根据使用率获取状态
    
    Args:
        percent: 使用百分比
        warning_threshold: 警告阈值
        critical_threshold: 严重警告阈值
        
    Returns:
        状态字符串
    """
    if percent >= critical_threshold:
        return "critical"
    elif percent >= warning_threshold:
        return "warning"
    else:
        return "normal"


@contextmanager
def get_db_connection():
    """
    获取数据库连接的上下文管理器
    
    Yields:
        sqlite3.Connection: 数据库连接
    """
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_database():
    """
    初始化数据库，创建表结构
    """
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # 创建模型记录表（简化版，只保留必要字段）
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS model_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    model_path TEXT UNIQUE NOT NULL,
                    model_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'failed',
                    pid INTEGER,
                    start_time TEXT,
                    end_time TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )

            # 创建用户表（简单明文存储）
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

            # 创建配置表（key-value 形式）
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

            # 创建索引
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_records_model_path ON model_records(model_path)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_records_status ON model_records(status)")

            # 检查用户表是否有账号，如果没有则插入默认账号
            cursor.execute("SELECT COUNT(*) as count FROM users")
            user_count = cursor.fetchone()["count"]
            
            if user_count == 0:
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                try:
                    cursor.execute(
                        "INSERT INTO users (username, password, created_at) VALUES (?, ?, ?)",
                        ("admin", "admin123", now)
                    )
                    print(f"[数据库] 已创建默认管理员账号: admin/admin123")
                except sqlite3.IntegrityError:
                    # 如果已存在（理论上不会发生，因为已经检查了数量），则跳过
                    pass

            conn.commit()
            print(f"[数据库] 数据库初始化成功，文件路径: {DB_FILE}")
    except Exception as e:
        print(f"[数据库] 数据库初始化失败: {str(e)}")
        print(f"[数据库] 数据库文件路径: {DB_FILE}")
        raise


# 启动时初始化数据库
init_database()


def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    """
    从 settings 表获取配置

    Args:
        key: 配置键
        default: 默认值

    Returns:
        配置值或默认值
    """
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cursor.fetchone()
        if row:
            return row["value"]
    return default


def set_setting(key: str, value: str) -> None:
    """
    设置配置值（存在则更新，不存在则插入）

    Args:
        key: 配置键
        value: 配置值
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, value, now),
        )


def get_monitor_path() -> str:
    """
    获取当前磁盘监控路径（优先从配置表读取）
    """
    return get_setting("monitor_path", MONITOR_PATH)


def get_model_root_dir() -> str:
    """
    获取当前模型下载根目录（优先从配置表读取）
    """
    return get_setting("model_root_dir", MODEL_LIST_PATH)


def get_current_user(x_auth_token: Optional[str] = Header(None)) -> str:
    """
    获取当前登录用户（依赖注入）

    Args:
        x_auth_token: 请求头中的认证 token

    Returns:
        用户名
    """
    if not x_auth_token:
        raise HTTPException(status_code=401, detail="未登录，缺少认证信息")

    username = active_tokens.get(x_auth_token)
    if not username:
        raise HTTPException(status_code=401, detail="登录已失效或无效的认证信息")

    return username


def load_unfinished_tasks():
    """
    启动时从数据库加载未完成的任务，用于恢复执行
    """
    global current_task
    
    # 获取所有下载中的模型
    downloading_models = get_models_by_status(['downloading'])
    
    # 检查它们是否真的还在运行
    for model in downloading_models:
        if model.get('pid'):
            # 检查进程是否还在运行
            if not check_process_running(model['pid']):
                # 进程已退出，检查任务状态
                model_root = get_model_root_dir()
                model_dir = os.path.join(model_root, model['model_name'])
                log_file = os.path.join(model_dir, f"{model['model_name']}-download.log")
                completed, status = check_model_completed(model, log_file)
                end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                update_model_status(model['model_path'], status, pid=None, end_time=end_time)
            else:
                # 进程还在运行，恢复 current_task
                if not current_task:
                    current_task = model


def upsert_model_record(model_path: str, model_name: str, status: str,
                       pid: Optional[int] = None, start_time: Optional[str] = None,
                       end_time: Optional[str] = None):
    """
    插入或更新模型记录
    
    Args:
        model_path: 完整模型路径
        model_name: 模型名称
        status: 状态
        pid: 进程ID（仅下载中时需要）
        start_time: 开始时间
        end_time: 结束时间
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db_connection() as conn:
        cursor = conn.cursor()
        # 检查是否存在
        cursor.execute("SELECT id FROM model_records WHERE model_path = ?", (model_path,))
        existing = cursor.fetchone()
        
        if existing:
            # 更新
            updates = ["status = ?", "updated_at = ?"]
            params = [status, now]
            
            if pid is not None:
                updates.append("pid = ?")
                params.append(pid)
            elif status != 'downloading':
                # 如果不是下载中状态，清除 pid
                updates.append("pid = NULL")
            
            if start_time:
                updates.append("start_time = ?")
                params.append(start_time)
            if end_time:
                updates.append("end_time = ?")
                params.append(end_time)
            
            params.append(model_path)
            cursor.execute(f"UPDATE model_records SET {', '.join(updates)} WHERE model_path = ?", params)
        else:
            # 插入
            cursor.execute("""
                INSERT INTO model_records 
                (model_path, model_name, status, pid, start_time, end_time, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (model_path, model_name, status, pid, start_time, end_time, now))


def update_model_status(model_path: str, status: str, pid: Optional[int] = None,
                       start_time: Optional[str] = None, end_time: Optional[str] = None):
    """
    更新模型状态
    
    Args:
        model_path: 完整模型路径
        status: 状态
        pid: 进程ID
        start_time: 开始时间
        end_time: 结束时间
    """
    upsert_model_record(model_path, "", status, pid, start_time, end_time)


def get_models_by_status(statuses: List[str]) -> List[Dict]:
    """
    根据状态获取模型列表
    
    Args:
        statuses: 状态列表
        
    Returns:
        模型列表
    """
    placeholders = ','.join(['?'] * len(statuses))
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"SELECT * FROM model_records WHERE status IN ({placeholders}) ORDER BY updated_at DESC", statuses)
        return [dict(row) for row in cursor.fetchall()]


def get_model_by_path(model_path: str) -> Optional[Dict]:
    """
    根据模型路径获取模型记录
    
    Args:
        model_path: 完整模型路径
        
    Returns:
        模型记录字典，如果不存在返回 None
    """
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM model_records WHERE model_path = ?", (model_path,))
        row = cursor.fetchone()
        if row:
            return dict(row)
        return None


def get_model_record_by_name(model_name: str) -> Optional[Dict]:
    """
    根据模型名称获取模型记录（优先匹配 model_name，如果没有则尝试从 model_path 匹配）
    
    Args:
        model_name: 模型名称
        
    Returns:
        模型记录字典，如果不存在返回 None
    """
    with get_db_connection() as conn:
        cursor = conn.cursor()
        # 先尝试精确匹配 model_name
        cursor.execute("SELECT * FROM model_records WHERE model_name = ? ORDER BY updated_at DESC LIMIT 1", (model_name,))
        row = cursor.fetchone()
        if row:
            return dict(row)
        # 如果没有，尝试从 model_path 匹配（以 /model_name 结尾）
        cursor.execute("SELECT * FROM model_records WHERE model_path LIKE ? ORDER BY updated_at DESC LIMIT 1", (f'%/{model_name}',))
        row = cursor.fetchone()
        if row:
            return dict(row)
        return None


def check_model_completed(model: Dict, log_file: str) -> Tuple[bool, str]:
    """
    检查模型下载是否完成
    
    Args:
        model: 模型记录字典
        log_file: 日志文件路径
        
    Returns:
        (是否完成, 状态: success/failed)
    """
    if not model.get('pid'):
        return False, "downloading"
    
    pid = model['pid']
    
    # 检查进程是否还在运行
    if check_process_running(pid):
        return False, "downloading"
    
    # 进程已退出，检查日志判断成功/失败
    if log_file and os.path.exists(log_file):
        try:
            with open(log_file, 'r', encoding='utf-8', errors='ignore') as f:
                lines = f.readlines()
                last_lines = ''.join(lines[-100:]) if len(lines) > 100 else ''.join(lines)
            
            # 检查是否有成功标记
            if "Successfully Downloaded from model" in last_lines:
                return True, "success"
            else:
                return True, "failed"
        except Exception:
            return True, "failed"
    else:
        return True, "failed"


@app.get("/", response_class=HTMLResponse)
async def read_root():
    """
    返回主页面
    """
    html_file = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(html_file):
        with open(html_file, "r", encoding="utf-8") as f:
            return f.read()
    return """
    <html>
        <head><title>磁盘空间监控</title></head>
        <body>
            <h1>磁盘空间监控</h1>
            <p>请确保 index.html 文件存在</p>
        </body>
    </html>
    """


@app.get("/api/disks", response_model=DiskListResponse)
async def get_disks():
    """
    获取所有磁盘分区的使用情况
    
    Returns:
        磁盘信息列表
    """
    try:
        platform = sys.platform
        platform_name = {
            'win32': 'Windows',
            'linux': 'Linux',
            'darwin': 'macOS'
        }.get(platform, platform)
        
        disks = []
        for partition in psutil.disk_partitions():
            try:
                usage = psutil.disk_usage(partition.mountpoint)
                percent = (usage.used / usage.total) * 100
                
                disk_info = DiskInfo(
                    path=partition.mountpoint,
                    device=partition.device,
                    fstype=partition.fstype,
                    total=usage.total,
                    used=usage.used,
                    free=usage.free,
                    percent=round(percent, 2),
                    total_formatted=format_bytes(usage.total),
                    used_formatted=format_bytes(usage.used),
                    free_formatted=format_bytes(usage.free),
                    status=get_status(percent)
                )
                disks.append(disk_info)
            except (PermissionError, OSError):
                # 跳过无权限访问的分区
                continue
        
        return DiskListResponse(
            platform=platform_name,
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            disks=disks
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取磁盘信息失败: {str(e)}")


@app.get("/api/config")
async def get_config():
    """
    获取配置的监控路径和模型下载目录

    Returns:
        配置信息
    """
    return {
        "monitor_path": get_monitor_path(),
        "model_list_path": get_model_root_dir(),
        "db_file": DB_FILE,
        "db_exists": os.path.exists(DB_FILE)
    }


@app.get("/api/disk/{path:path}")
async def get_disk_info(path: str):
    """
    获取指定路径的磁盘信息
    
    Args:
        path: 磁盘路径（URL 编码）
        
    Returns:
        磁盘信息
    """
    try:
        # URL 解码路径
        decoded_path = urllib.parse.unquote(path)
        
        # 规范化路径
        if not os.path.isabs(decoded_path):
            # 如果是相对路径，转换为绝对路径
            decoded_path = os.path.abspath(decoded_path)
        
        # 获取磁盘使用情况
        usage = psutil.disk_usage(decoded_path)
        percent = (usage.used / usage.total) * 100
        
        # 尝试获取设备信息
        device = ""
        fstype = ""
        for partition in psutil.disk_partitions():
            try:
                # 检查路径是否在该分区上
                if os.path.commonpath([decoded_path, partition.mountpoint]) == partition.mountpoint:
                    device = partition.device
                    fstype = partition.fstype
                    break
            except (ValueError, OSError):
                continue
        
        return DiskInfo(
            path=decoded_path,
            device=device,
            fstype=fstype,
            total=usage.total,
            used=usage.used,
            free=usage.free,
            percent=round(percent, 2),
            total_formatted=format_bytes(usage.total),
            used_formatted=format_bytes(usage.used),
            free_formatted=format_bytes(usage.free),
            status=get_status(percent)
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"无权限访问路径: {path}")
    except OSError as e:
        raise HTTPException(status_code=404, detail=f"路径不存在或无法访问: {path} ({str(e)})")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"无法获取路径 {path} 的磁盘信息: {str(e)}")


@app.get("/api/list/{path:path}", response_model=DirectoryListResponse)
async def list_directory(path: str):
    """
    列出指定路径下的文件和目录（Linux）
    
    Args:
        path: 目录路径（URL 编码）
        
    Returns:
        目录内容列表
    """
    try:
        # URL 解码路径
        decoded_path = urllib.parse.unquote(path)
        
        # 规范化路径
        if not os.path.isabs(decoded_path):
            decoded_path = os.path.abspath(decoded_path)
        
        # 检查路径是否存在
        if not os.path.exists(decoded_path):
            raise HTTPException(status_code=404, detail=f"路径不存在: {decoded_path}")
        
        # 检查是否为目录
        if not os.path.isdir(decoded_path):
            raise HTTPException(status_code=400, detail=f"路径不是目录: {decoded_path}")
        
        # 获取父目录路径
        parent_path = None
        if decoded_path != "/":
            parent_dir = os.path.dirname(decoded_path)
            if parent_dir != decoded_path:  # 避免根目录的父目录是自身
                parent_path = parent_dir
        
        # 列出目录内容
        items = []
        try:
            entries = os.listdir(decoded_path)
            # 排序：目录在前，然后按名称排序
            entries.sort(key=lambda x: (not os.path.isdir(os.path.join(decoded_path, x)), x.lower()))
            
            for entry in entries:
                entry_path = os.path.join(decoded_path, entry)
                try:
                    stat_info = os.stat(entry_path)
                    is_directory = os.path.isdir(entry_path)
                    
                    # 获取文件大小（目录为 0）
                    size = 0 if is_directory else stat_info.st_size
                    
                    # 获取修改时间
                    modified_time = datetime.fromtimestamp(stat_info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                    
                    # 获取权限（Linux）
                    try:
                        mode = stat_info.st_mode
                        permissions = stat.filemode(mode)
                    except:
                        permissions = "-"
                    
                    items.append(FileItem(
                        name=entry,
                        path=entry_path,
                        is_directory=is_directory,
                        size=size,
                        size_formatted=format_bytes(size) if not is_directory else "-",
                        modified_time=modified_time,
                        permissions=permissions
                    ))
                except (PermissionError, OSError) as e:
                    # 跳过无权限访问的文件/目录
                    continue
        except PermissionError:
            raise HTTPException(status_code=403, detail=f"无权限访问目录: {decoded_path}")
        
        return DirectoryListResponse(
            current_path=decoded_path,
            parent_path=parent_path,
            items=items,
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"无法列出目录内容: {str(e)}")


class FolderListResponse(BaseModel):
    """文件夹列表响应模型"""
    path: str
    folders: List[str]
    folder_sizes: Dict[str, str]
    folder_statuses: Dict[str, str]
    timestamp: str


class TaskRequest(BaseModel):
    """任务提交请求模型"""
    command: str


class PathSettingRequest(BaseModel):
    """路径配置请求模型"""
    path: str


class UserRequest(BaseModel):
    """用户注册/登录请求模型"""
    username: str
    password: str


class StopTaskRequest(BaseModel):
    """停止下载请求模型"""
    model_path: str


class DeleteModelRequest(BaseModel):
    """删除模型请求模型"""
    model_path: Optional[str] = None
    model_name: Optional[str] = None

class ModelInfo(BaseModel):
    """模型信息模型"""
    model_path: str
    model_name: str
    status: str  # waiting, downloading, success, failed
    pid: Optional[int]
    start_time: Optional[str]
    end_time: Optional[str]


class ModelListResponse(BaseModel):
    """模型列表响应模型"""
    models: List[ModelInfo]
    current_downloading: Optional[ModelInfo]


@app.get("/api/model-folders", response_model=FolderListResponse)
async def get_model_folders():
    """
    获取模型目录下的文件夹列表（只返回文件夹，不包含文件）
    
    Returns:
        文件夹列表
    """
    try:
        model_root = get_model_root_dir()

        # 检查路径是否存在
        if not os.path.exists(model_root):
            raise HTTPException(status_code=404, detail=f"模型目录不存在: {model_root}")

        # 检查是否为目录
        if not os.path.isdir(model_root):
            raise HTTPException(status_code=400, detail=f"路径不是目录: {model_root}")
        
        # 列出目录内容，只返回文件夹，并计算每个目录大小和下载状态
        folders: List[str] = []
        folder_sizes: Dict[str, str] = {}
        folder_statuses: Dict[str, str] = {}
        try:
            entries = os.listdir(model_root)
            for entry in entries:
                entry_path = os.path.join(model_root, entry)
                # 只添加目录
                if os.path.isdir(entry_path):
                    folders.append(entry)
                    # 计算目录大小（递归遍历），忽略权限错误的文件
                    total_size = 0
                    try:
                        for root, _, files in os.walk(entry_path):
                            for name in files:
                                file_path = os.path.join(root, name)
                                try:
                                    total_size += os.path.getsize(file_path)
                                except (OSError, PermissionError):
                                    continue
                    except (OSError, PermissionError):
                        total_size = 0
                    # 使用已有的 format_bytes 辅助函数格式化大小
                    folder_sizes[entry] = format_bytes(total_size)

                    # 读取对应日志，判断该模型最近一次下载状态
                    log_filename = f"{entry}-download.log"
                    log_path = os.path.join(entry_path, log_filename)
                    status = "failed"  # 默认当作下载异常，除非明确成功或正在下载
                    if os.path.exists(log_path):
                        try:
                            with open(log_path, "r", encoding="utf-8", errors="ignore") as lf:
                                log_lines = lf.readlines()
                                last_lines = "".join(log_lines[-100:]) if len(log_lines) > 100 else "".join(log_lines)

                            # 成功标记 → 下载成功
                            if "Successfully Downloaded from model" in last_lines:
                                status = "success"
                            else:
                                # 只要没有成功标记，不管有没有明显错误，都当作“下载异常”
                                status = "failed"
                        except Exception:
                            status = "failed"
                    else:
                        # 没有日志文件 → 当作下载异常
                        status = "failed"

                    # 如果有正在下载的模型，则覆盖为 downloading 状态
                    downloading_models = get_models_by_status(['downloading'])
                    for model in downloading_models:
                        if model.get("model_name") == entry:
                            status = "downloading"
                            break
                    folder_statuses[entry] = status
            
            # 按名称排序
            folders.sort(key=str.lower)
        except PermissionError:
            raise HTTPException(status_code=403, detail=f"无权限访问目录: {model_root}")
        
        return FolderListResponse(
            path=model_root,
            folders=folders,
            folder_sizes=folder_sizes,
            folder_statuses=folder_statuses,
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"无法获取文件夹列表: {str(e)}")


class LogResponse(BaseModel):
    """日志响应模型"""
    folder_name: str
    log_file: str
    log_path: str
    content: str
    lines: int
    timestamp: str


@app.get("/api/model-log/{folder_name}", response_model=LogResponse)
async def get_model_log(folder_name: str, lines: int = 100):
    """
    获取指定文件夹的下载日志内容
    
    Args:
        folder_name: 文件夹名称
        lines: 要获取的行数（默认100行，类似 tail -n）
        
    Returns:
        日志内容
    """
    try:
        # 构建日志文件路径：{文件夹名}-download.log
        log_filename = f"{folder_name}-download.log"
        model_root = get_model_root_dir()
        folder_path = os.path.join(model_root, folder_name)
        log_path = os.path.join(folder_path, log_filename)
        
        # 检查文件夹是否存在
        if not os.path.exists(folder_path):
            raise HTTPException(status_code=404, detail=f"文件夹不存在: {folder_name}")
        
        if not os.path.isdir(folder_path):
            raise HTTPException(status_code=400, detail=f"路径不是文件夹: {folder_name}")
        
        # 检查日志文件是否存在
        if not os.path.exists(log_path):
            return LogResponse(
                folder_name=folder_name,
                log_file=log_filename,
                log_path=log_path,
                content="日志文件不存在",
                lines=0,
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            )
        
        # 使用 tail 命令获取日志内容（类似 tail -n）
        try:
            result = subprocess.run(
                ['tail', '-n', str(lines), log_path],
                capture_output=True,
                text=True,
                timeout=5
            )
            
            if result.returncode != 0:
                raise HTTPException(
                    status_code=500,
                    detail=f"执行 tail 命令失败: {result.stderr}"
                )
            
            log_content = result.stdout
            line_count = len(log_content.splitlines())
            
        except FileNotFoundError:
            # 如果 tail 命令不存在，使用 Python 读取文件最后几行
            with open(log_path, 'r', encoding='utf-8', errors='ignore') as f:
                all_lines = f.readlines()
                last_lines = all_lines[-lines:] if len(all_lines) > lines else all_lines
                log_content = ''.join(last_lines)
                line_count = len(last_lines)
        
        return LogResponse(
            folder_name=folder_name,
            log_file=log_filename,
            log_path=log_path,
            content=log_content,
            lines=line_count,
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )
        
    except HTTPException:
        raise
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"无权限访问日志文件: {log_path}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"无法获取日志内容: {str(e)}")


@app.get("/api/model-log-stream/{folder_name}")
async def stream_model_log(folder_name: str):
    """
    流式获取日志内容（类似 tail -f）
    使用 Server-Sent Events (SSE)
    
    Args:
        folder_name: 文件夹名称
    """
    async def generate():
        log_filename = f"{folder_name}-download.log"
        model_root = get_model_root_dir()
        folder_path = os.path.join(model_root, folder_name)
        log_path = os.path.join(folder_path, log_filename)
        
        if not os.path.exists(log_path):
            yield f"data: {json.dumps({'error': '日志文件不存在'})}\n\n"
            return
        
        try:
            # 使用 tail -f 命令持续读取日志
            process = subprocess.Popen(
                ['tail', '-f', log_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1
            )
            
            try:
                for line in iter(process.stdout.readline, ''):
                    if not line:
                        break
                    yield f"data: {json.dumps({'content': line})}\n\n"
            finally:
                process.terminate()
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"
    
    return StreamingResponse(generate(), media_type="text/event-stream")


def check_process_running(pid: int, expected_command: Optional[str] = None) -> bool:
    """
    检查进程是否还在运行
    
    Args:
        pid: 进程ID
        expected_command: 期望的命令字符串，用于避免 PID 被复用导致误判
        
    Returns:
        是否运行中
    """
    try:
        proc = psutil.Process(pid)
        # 进程必须实际在运行，且不是僵尸
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        
        # 如果提供了期望命令，进一步校验命令行，避免 PID 被系统复用造成“假运行”
        if expected_command:
            try:
                cmdline = " ".join(proc.cmdline())
                if expected_command.strip() and expected_command.strip() not in cmdline:
                    return False
            except (psutil.AccessDenied, psutil.ZombieProcess):
                # 无法访问命令行时，只根据运行状态判断
                pass
        
        return True
    except (psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
        return False




@app.post("/api/submit-task")
async def submit_task(request: TaskRequest, user: str = Depends(get_current_user)):
    """
    提交下载任务
    
    Args:
        request: 任务请求
        
    Returns:
        模型信息
    """
    global current_task
    
    # 解析命令，提取模型路径、模型名称和目录路径
    model_path = None  # 完整模型路径，如 ZhipuAI/GLM-4.6-FP8
    model_name = None
    model_dir = None
    
    try:
        # 使用 shlex 安全拆分命令
        tokens = shlex.split(request.command)
        
        # 优先查找 --model 参数，提取完整模型路径
        if "--model" in tokens:
            idx = tokens.index("--model")
            if idx + 1 < len(tokens):
                model_arg = tokens[idx + 1]
                model_path = model_arg  # 保存完整路径，如 ZhipuAI/GLM-4.6-FP8
                # 提取模型名称
                if "/" in model_arg:
                    model_name = model_arg.split("/")[-1]
                else:
                    model_name = model_arg
                # 更新默认目录路径（基于当前配置的模型根目录）
                model_root = get_model_root_dir()
                model_dir = os.path.join(model_root, model_name)
        else:
            # 回退逻辑：保持之前的匹配方式，兼容旧命令
            match = re.search(r"modelscope\s+download\s+([^\s]+)", request.command)
            if match:
                model_arg = match.group(1)
                model_path = model_arg
                if "/" in model_arg:
                    model_name = model_arg.split("/")[-1]
                else:
                    model_name = model_arg
                model_root = get_model_root_dir()
                model_dir = os.path.join(model_root, model_name)
        
        # 查找 --local_dir 参数，如果存在则使用指定的目录
        if "--local_dir" in tokens:
            idx = tokens.index("--local_dir")
            if idx + 1 < len(tokens):
                model_dir = tokens[idx + 1]
    except Exception:
        raise HTTPException(status_code=400, detail="无法解析命令，请确保包含 --model 参数")
    
    if not model_path or not model_name:
        raise HTTPException(status_code=400, detail="无法从命令中提取模型路径")

    # 如果已经有该模型的记录，并且状态为 success，直接提示已下载完成
    existing_model = get_model_by_path(model_path)
    if existing_model and existing_model.get("status") == "success":
        raise HTTPException(
            status_code=400,
            detail=f"模型已下载完成: {model_path}，请先核对是否需要重新下载。"
        )
    
    # 检查并创建目录
    if not os.path.exists(model_dir):
        try:
            os.makedirs(model_dir, exist_ok=True)
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail=f"无法创建模型目录 {model_dir}: {str(e)}"
            )
    
    # 创建或更新模型记录，状态为 waiting
    upsert_model_record(model_path, model_name, "waiting")
    
    # 如果没有正在执行的任务，立即执行
    if current_task is None:
        await start_next_task()
    
    model = get_model_by_path(model_path)
    return ModelInfo(
        model_path=model['model_path'],
        model_name=model['model_name'],
        status=model['status'],
        pid=model.get('pid'),
        start_time=model.get('start_time'),
        end_time=model.get('end_time')
    )


async def start_next_task():
    """
    开始执行下一个等待中的下载任务
    """
    global current_task
    
    # 找到第一个等待中的模型
    waiting_models = get_models_by_status(['waiting'])
    for model in waiting_models:
        model_root = get_model_root_dir()
        model_dir = os.path.join(model_root, model['model_name'])
        log_file = os.path.join(model_dir, f"{model['model_name']}-download.log")
        
        # 构造下载命令
        command = f"modelscope download --model {model['model_path']} --local_dir {model_dir}"
        
        try:
            # 打开日志文件（追加模式）
            with open(log_file, 'a', encoding='utf-8') as log_f:
                log_f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 启动下载: {command}\n")
                log_f.flush()
                
                # 执行命令（后台运行）
                escaped_command = command.replace("'", "'\\''")
                full_command = f"bash -lc '{escaped_command}'"
                process = subprocess.Popen(
                    full_command,
                    shell=True,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    cwd=os.getcwd(),
                )
            
            start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            update_model_status(model['model_path'], 'downloading', pid=process.pid, start_time=start_time)
            
            # 更新 current_task
            current_task = get_model_by_path(model['model_path'])
            
            return True
        except Exception as e:
            # 如果启动失败，标记为失败
            end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            update_model_status(model['model_path'], 'failed', end_time=end_time)
            try:
                with open(log_file, 'a', encoding='utf-8') as log_f:
                    log_f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 启动失败: {e}\n")
            except:
                pass
            continue
    
    current_task = None
    return False


@app.get("/api/model-status/{model_path:path}", response_model=ModelInfo)
async def get_model_status(model_path: str):
    """
    获取模型状态
    
    Args:
        model_path: 模型路径（URL 编码）
        
    Returns:
        模型信息
    """
    global current_task
    
    # URL 解码
    decoded_path = urllib.parse.unquote(model_path)
    
    # 查找模型
    model = get_model_by_path(decoded_path)
    if not model:
        raise HTTPException(status_code=404, detail=f"模型不存在: {decoded_path}")
    
    # 如果模型正在下载，检查状态
    if model['status'] == 'downloading' and model.get('pid'):
        model_dir = os.path.join(MODEL_LIST_PATH, model['model_name'])
        log_file = os.path.join(model_dir, f"{model['model_name']}-download.log")
        completed, status = check_model_completed(model, log_file)
        if completed:
            end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            update_model_status(decoded_path, status, pid=None, end_time=end_time)
            
            # 如果当前任务完成，开始下一个
            if current_task and current_task['model_path'] == decoded_path:
                current_task = None
                await start_next_task()
            
            # 重新获取模型（已更新）
            model = get_model_by_path(decoded_path)
    
    return ModelInfo(
        model_path=model['model_path'],
        model_name=model['model_name'],
        status=model['status'],
        pid=model.get('pid'),
        start_time=model.get('start_time'),
        end_time=model.get('end_time')
    )


@app.get("/api/check-process/{pid}")
async def check_process(pid: int):
    """
    检查进程是否运行
    
    Args:
        pid: 进程ID
        
    Returns:
        进程状态
    """
    running = check_process_running(pid)
    return {
        "pid": pid,
        "running": running
    }


def extract_model_path_from_log(log_path: str) -> Optional[str]:
    """
    从日志文件中提取模型路径
    
    Args:
        log_path: 日志文件路径
        
    Returns:
        模型路径（如 ZhipuAI/GLM-4.6-FP8），如果无法提取返回 None
    """
    if not os.path.exists(log_path):
        return None
    
    try:
        with open(log_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
            
        # 尝试从日志中提取 --model 参数
        # 匹配模式：--model ZhipuAI/GLM-4.6-FP8 或 --model=ZhipuAI/GLM-4.6-FP8
        patterns = [
            r'--model\s+([^\s]+)',  # --model ZhipuAI/GLM-4.6-FP8
            r'--model=([^\s]+)',     # --model=ZhipuAI/GLM-4.6-FP8
            r'modelscope\s+download\s+--model\s+([^\s]+)',  # modelscope download --model ...
            r'modelscope\s+download\s+([^\s]+)',  # modelscope download ZhipuAI/GLM-4.6-FP8
        ]
        
        for pattern in patterns:
            match = re.search(pattern, content)
            if match:
                model_path = match.group(1).strip()
                # 验证格式：应该包含 / 分隔符（provider/model_name）
                if '/' in model_path and len(model_path.split('/')) == 2:
                    return model_path
        
        return None
    except Exception:
        return None


def scan_and_import_existing_models() -> Dict[str, any]:
    """
    扫描模型目录，将现有模型导入到数据库
    
    Returns:
        导入结果统计
    """
    imported_count = 0
    skipped_count = 0
    failed_count = 0
    details = []
    
    model_root = get_model_root_dir()
    if not os.path.exists(model_root) or not os.path.isdir(model_root):
        return {
            "success": False,
            "message": f"模型目录不存在或不是目录: {MODEL_LIST_PATH}",
            "imported": 0,
            "skipped": 0,
            "failed": 0,
            "details": []
        }
    
    try:
        entries = os.listdir(model_root)
        for entry in entries:
            entry_path = os.path.join(model_root, entry)
            
            # 只处理目录
            if not os.path.isdir(entry_path):
                continue
            
            model_name = entry
            log_filename = f"{model_name}-download.log"
            log_path = os.path.join(entry_path, log_filename)
            
            # 检查是否已经在数据库中
            existing_record = get_model_record_by_name(model_name)
            if existing_record:
                skipped_count += 1
                details.append({
                    "model_name": model_name,
                    "status": "skipped",
                    "reason": "已存在于数据库中"
                })
                continue
            
            # 尝试从日志中提取模型路径
            model_path = None
            model_provider = None
            status = "failed"  # 默认状态
            
            if os.path.exists(log_path):
                # 从日志提取模型路径
                model_path = extract_model_path_from_log(log_path)
                
                # 读取日志判断状态
                try:
                    with open(log_path, 'r', encoding='utf-8', errors='ignore') as f:
                        log_content = f.read()
                        if "Successfully Downloaded from model" in log_content:
                            status = "success"
                except Exception:
                    pass
            
            # 如果无法从日志提取，尝试从目录名推断（但无法确定完整路径）
            if not model_path:
                # 无法确定完整路径，但可以创建记录（model_path 为 None）
                # 这样至少可以在数据库中看到这个模型，只是无法重新下载
                model_path = None
                model_provider = None
            else:
                # 解析模型提供者
                if '/' in model_path:
                    parts = model_path.split('/')
                    model_provider = parts[0]
                    model_name_from_path = parts[-1]
                    # 如果目录名和路径中的模型名不一致，使用路径中的
                    if model_name_from_path != model_name:
                        model_name = model_name_from_path
            
            # 计算文件夹大小
            try:
                total_size = 0
                for root, _, files in os.walk(entry_path):
                    for name in files:
                        file_path = os.path.join(root, name)
                        try:
                            total_size += os.path.getsize(file_path)
                        except (OSError, PermissionError):
                            continue
                folder_size = format_bytes(total_size)
            except Exception:
                folder_size = "未知"
            
            # 插入到数据库
            try:
                # 如果 model_path 为 None，使用目录名作为 model_path（标记为未知）
                final_model_path = model_path if model_path else f"unknown/{model_name}"
                
                # 使用新的简化表结构
                upsert_model_record(final_model_path, model_name, status)
                imported_count += 1
                details.append({
                    "model_name": model_name,
                    "model_path": final_model_path,
                    "status": "imported",
                    "db_status": status,
                    "reason": "从日志提取模型路径" if model_path else "无法从日志提取完整模型路径，已标记为 unknown/"
                })
            except Exception as e:
                failed_count += 1
                details.append({
                    "model_name": model_name,
                    "status": "failed",
                    "reason": f"数据库插入失败: {str(e)}"
                })
        
        return {
            "success": True,
            "message": f"扫描完成：导入 {imported_count} 个，跳过 {skipped_count} 个，失败 {failed_count} 个",
            "imported": imported_count,
            "skipped": skipped_count,
            "failed": failed_count,
            "details": details
        }
    except Exception as e:
        return {
            "success": False,
            "message": f"扫描过程出错: {str(e)}",
            "imported": imported_count,
            "skipped": skipped_count,
            "failed": failed_count,
            "details": details
        }


@app.post("/api/import-existing-models")
async def import_existing_models(user: str = Depends(get_current_user)):
    """
    扫描并导入现有模型到数据库

    Returns:
        导入结果
    """
    result = scan_and_import_existing_models()
    return result


@app.post("/api/stop-download")
async def stop_download(req: StopTaskRequest, user: str = Depends(get_current_user)):
    """
    停止正在下载的模型（通过 PID 直接终止进程，并将状态标记为 failed）
    """
    model = get_model_by_path(req.model_path)
    if not model:
        raise HTTPException(status_code=404, detail=f"未找到模型记录: {req.model_path}")

    pid = model.get("pid")
    if not pid:
        raise HTTPException(status_code=400, detail="当前模型没有正在运行的下载任务")

    # 尝试结束进程
    try:
        os.kill(pid, 9)
    except ProcessLookupError:
        # 进程可能已经结束，忽略
        pass
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"停止下载失败: {str(e)}")

    # 标记为 failed，清空 pid，设置结束时间
    end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    update_model_status(req.model_path, "failed", pid=None, end_time=end_time)

    # 如果当前任务就是这个模型，清空 current_task 并尝试启动下一个
    global current_task
    if current_task and current_task.get("model_path") == req.model_path:
        current_task = None
        await start_next_task()

    return {"success": True, "message": "已停止下载并标记为下载异常"}


@app.post("/api/delete-model")
async def delete_model(req: DeleteModelRequest, user: str = Depends(get_current_user)):
    """
    删除模型目录并移除模型记录
    支持通过 model_path 或 model_name 删除
    """
    # 优先使用 model_path，如果没有则使用 model_name 查找
    model = None
    if req.model_path:
        model = get_model_by_path(req.model_path)
    elif req.model_name:
        model = get_model_record_by_name(req.model_name)
    
    if not model:
        error_msg = f"未找到模型记录"
        if req.model_path:
            error_msg += f": {req.model_path}"
        elif req.model_name:
            error_msg += f": {req.model_name}"
        raise HTTPException(status_code=404, detail=error_msg)

    model_path = model["model_path"]
    model_root = get_model_root_dir()
    model_name = model["model_name"]
    model_dir = os.path.join(model_root, model_name)

    # 安全起见，确保目录在 model_root 下
    model_dir = os.path.abspath(model_dir)
    if not model_dir.startswith(os.path.abspath(model_root)):
        raise HTTPException(status_code=400, detail="模型目录不在配置的模型根目录下，拒绝删除")

    # 删除目录
    try:
        if os.path.exists(model_dir) and os.path.isdir(model_dir):
            import shutil
            shutil.rmtree(model_dir)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"删除模型目录失败: {str(e)}")

    # 删除数据库中的模型记录
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM model_records WHERE model_path = ?", (model_path,))

    # 如果 current_task 是这个模型，也清空
    global current_task
    if current_task and current_task.get("model_path") == model_path:
        current_task = None

    return {"success": True, "message": "模型已删除"}


@app.post("/api/settings/monitor-path")
async def update_monitor_path(request: PathSettingRequest):
    """
    更新磁盘监控路径

    Args:
        request: 包含新路径的请求
    """
    if not request.path:
        raise HTTPException(status_code=400, detail="路径不能为空")

    # 这里只保存配置，不强制要求路径存在，查询时会有更详细的错误信息
    set_setting("monitor_path", request.path)
    return {"success": True, "monitor_path": request.path}


@app.post("/api/settings/model-root-dir")
async def update_model_root_dir(request: PathSettingRequest, user: str = Depends(get_current_user)):
    """
    更新模型下载根目录

    Args:
        request: 包含新根目录路径的请求
    """
    if not request.path:
        raise HTTPException(status_code=400, detail="路径不能为空")

    # 如果目录不存在，尝试创建
    try:
        if not os.path.exists(request.path):
            os.makedirs(request.path, exist_ok=True)
        elif not os.path.isdir(request.path):
            raise HTTPException(status_code=400, detail=f"路径不是目录: {request.path}")
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"无法创建或访问目录 {request.path}: {str(e)}")

    set_setting("model_root_dir", request.path)
    return {"success": True, "model_root_dir": request.path}


@app.post("/api/login")
async def login(user_req: UserRequest):
    """
    用户登录，返回简单的 token
    """
    username = user_req.username.strip()
    password = user_req.password.strip()

    if not username or not password:
        raise HTTPException(status_code=400, detail="用户名和密码不能为空")

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id FROM users WHERE username = ? AND password = ?",
            (username, password),
        )
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=400, detail="用户名或密码错误")

    # 生成简单 token 并保存在内存中
    token = uuid.uuid4().hex
    active_tokens[token] = username

    return {"success": True, "token": token, "username": username}


@app.get("/api/me")
async def get_me(user: str = Depends(get_current_user)):
    """
    获取当前登录用户信息
    """
    return {"username": user}


@app.post("/api/redownload/{model_name}")
async def redownload_model(model_name: str, user: str = Depends(get_current_user)):
    """
    重新下载失败的模型
    
    Args:
        model_name: 模型名称
        
    Returns:
        模型信息
    """
    # 从数据库获取模型记录
    model_record = get_model_record_by_name(model_name)
    if not model_record or not model_record.get('model_path'):
        raise HTTPException(
            status_code=404,
            detail=f"找不到模型记录或模型路径: {model_name}。无法重新下载，请手动输入完整模型路径。"
        )
    
    model_path = model_record['model_path']
    
    # 检查是否是 unknown/ 前缀（无法确定完整路径）
    if model_path.startswith('unknown/'):
        raise HTTPException(
            status_code=400,
            detail=f"模型 {model_name} 的完整路径未知（标记为 unknown/），无法自动重新下载。请手动输入完整模型路径。"
        )
    
    # 更新模型状态为 waiting，等待下载
    upsert_model_record(model_path, model_name, "waiting")
    
    # 如果没有正在执行的任务，立即执行
    if current_task is None:
        await start_next_task()
    
    model = get_model_by_path(model_path)
    return ModelInfo(
        model_path=model['model_path'],
        model_name=model['model_name'],
        status=model['status'],
        pid=model.get('pid'),
        start_time=model.get('start_time'),
        end_time=model.get('end_time')
    )


@app.get("/api/model-list", response_model=ModelListResponse)
async def get_model_list():
    """
    获取模型列表
    
    Returns:
        模型列表信息
    """
    global current_task
    
    # 更新所有下载中模型的状态
    downloading_models = get_models_by_status(['downloading'])
    for model in downloading_models:
        if model.get('pid'):
            model_dir = os.path.join(MODEL_LIST_PATH, model['model_name'])
            log_file = os.path.join(model_dir, f"{model['model_name']}-download.log")
            completed, status = check_model_completed(model, log_file)
            if completed:
                end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                update_model_status(model['model_path'], status, pid=None, end_time=end_time)
    
    # 如果当前任务完成，开始下一个
    if current_task:
        updated_model = get_model_by_path(current_task['model_path'])
        if updated_model and updated_model['status'] in ['success', 'failed']:
            current_task = None
            await start_next_task()
    
    # 获取所有模型（等待中、下载中、失败的）
    active_models = get_models_by_status(['waiting', 'downloading', 'failed'])
    
    # 构建响应
    models_info = [
        ModelInfo(
            model_path=m['model_path'],
            model_name=m['model_name'],
            status=m['status'],
            pid=m.get('pid'),
            start_time=m.get('start_time'),
            end_time=m.get('end_time')
        )
        for m in active_models
    ]
    
    current_downloading = None
    if current_task:
        updated_current = get_model_by_path(current_task['model_path'])
        if updated_current:
            current_task = updated_current
            current_downloading = ModelInfo(
                model_path=current_task['model_path'],
                model_name=current_task['model_name'],
                status=current_task['status'],
                pid=current_task.get('pid'),
                start_time=current_task.get('start_time'),
                end_time=current_task.get('end_time')
            )
    
    return ModelListResponse(
        models=models_info,
        current_downloading=current_downloading
    )


# 启动时加载未完成的任务（必须在所有函数定义之后调用）
load_unfinished_tasks()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)

