// 跟之前location_review_web的api/client.ts同一个思路(那个项目已下线，
// 但错误处理这套模式值得复用)：后端FastAPI的HTTPException统一返回
// {"detail": "..."}这个JSON形状，优先把detail提出来当错误信息展示给用户，
// 不是把整段JSON原文丢出去。这个看板目前没有鉴权(跟其余/aliyun/*接口的
// "内部人数可控"假设一致)，不用处理401/token。
export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "";

export async function apiFetch<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, { ...options, headers });
  } catch (err) {
    throw new ApiError(`连不上后端(${API_BASE_URL || "同源"})：${(err as Error).message}`, 0);
  }

  if (!response.ok) {
    const text = await response.text().catch(() => "");
    let message = text;
    try {
      const parsed = JSON.parse(text) as { detail?: unknown };
      if (typeof parsed.detail === "string" && parsed.detail) {
        message = parsed.detail;
      }
    } catch {
      // 不是JSON，用原始文本
    }
    throw new ApiError(message || `请求失败: ${response.status}`, response.status);
  }

  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}
