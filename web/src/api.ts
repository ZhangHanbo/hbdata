// Keep credentials in memory. Remove any startup fragment before rendering the UI.
const local = ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname)
export function takeToken() {
  const fragment = new URLSearchParams(location.hash.slice(1))
  if (location.hash || location.search) history.replaceState(null, '', location.pathname)
  return local ? fragment.get('token')?.trim() || '' : ''
}

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string) {
    super(message)
  }
}

export async function request<T>(token: string, operation: string, data?: object): Promise<T> {
  if (!local) throw new ApiError(0, 'LOCAL_ONLY', '请从本机地址打开 HBData 管理台。')
  let reply: Response
  try {
    reply = await fetch('/api/v1/' + operation, {
      method: data === undefined ? 'GET' : 'POST',
      headers: {
        Authorization: 'Bearer ' + token,
        ...(data === undefined ? {} : { 'X-HBData-Request': '1', 'Content-Type': 'application/json' }),
      },
      credentials: 'omit',
      redirect: 'error',
      mode: 'same-origin',
      cache: 'no-store',
      signal: AbortSignal.timeout(data === undefined ? 15000 : operation.split('?')[0] === 'monitor/scan' ? 600000 : 60000),
      body: data === undefined ? undefined : JSON.stringify(data),
    })
  } catch {
    if (operation.split('?')[0] === 'monitor/scan') {
      throw new ApiError(0, 'NETWORK', '未收到刷新结果，请稍后重新打开页面核对上次刷新时间。')
    }
    throw new ApiError(0, 'NETWORK', data === undefined
      ? '无法连接本机服务。请确认服务正在运行后重试。'
      : '服务未返回操作结果。请先刷新并核对审计记录，避免重复提交。')
  }
  const body = await reply.json().catch(() => null)
  if (!reply.ok) {
    const error = body?.error
    throw new ApiError(reply.status, error?.code || String(reply.status),
      typeof error?.message === 'string' ? error.message : '请求失败，请核对权限和输入。')
  }
  if (body === null) throw new ApiError(reply.status, 'FORMAT', '服务响应格式异常，请检查客户端与服务端版本。')
  return body
}

export function describe(error: unknown) {
  if (!(error instanceof ApiError)) return '操作未完成，请刷新后核对结果。'
  if (error.status === 401) return '令牌无效或已过期，请重新连接。'
  return error.message + ' (' + error.code + ')'
}

export type Command = <T>(operation: string, data: object) => Promise<T>
