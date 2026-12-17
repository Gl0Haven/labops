import { BusinessError } from '@kit.BasicServicesKit';
import { pushService } from '@kit.PushKit';

export function pushKitErrorCode(error: BusinessError | undefined): number | undefined {
  if (error === undefined) {
    return undefined;
  }
  const code: number = error.code;
  if (typeof code !== 'number' || !Number.isInteger(code) || code < 0) {
    return undefined;
  }
  return code;
}

export function pushKitErrorReason(code: number | undefined): string {
  switch (code) {
    case 401:
      return '请确认应用使用 Stage 模型和匹配的 Push Kit API。';
    case 1000900001:
      return 'Push Kit 系统内部错误，请稍后重试。';
    case 1000900008:
      return '无法连接 Push Kit 服务，请检查网络后重试。';
    case 1000900009:
      return 'Push Kit 服务内部错误，请稍后重试。';
    case 1000900010:
      return '应用身份无效，请使用与 AppGallery Connect 包名和签名 profile 匹配的安装包。';
    case 1000900011:
      return '设备网络不可用，请联网后重试。';
    case 1000900012:
      return 'Push Kit 权益未开通，请在 AppGallery Connect 开通 Push Kit 并更新签名 profile。';
    case 1000900013:
      return '应用与设备区域不符合 Push Kit 要求，请检查数据处理位置和设备所在区域。';
    case 1000900014:
      return '当前设备不支持获取 Push token，请核对设备型号和系统 API 能力。';
    default:
      return '请根据该 OS 错误码检查 Push Kit 配置后重试。';
  }
}

export function pushKitErrorMessage(operation: string, code: number | undefined): string {
  if (code === undefined) {
    return operation + '失败：系统未返回 OS 错误码，请检查 Push Kit 配置后重试。';
  }
  return operation + '失败（OS 错误码 ' + String(code) + '）：' + pushKitErrorReason(code);
}

export class PushKitManagerError extends Error {
  public readonly code: number | undefined;

  public constructor(message: string, code: number | undefined = undefined) {
    super(message);
    this.code = code;
  }
}

export class PushKitManager {
  public async getToken(): Promise<string> {
    try {
      const token: string = await pushService.getToken();
      if (typeof token !== 'string' || token.trim().length === 0) {
        throw new PushKitManagerError('获取 Push token 失败：系统未返回有效 token，请检查 Push Kit 配置后重试。');
      }
      return token.trim();
    } catch (error) {
      if (error instanceof PushKitManagerError) {
        throw error;
      }
      const code: number | undefined = pushKitErrorCode(error as BusinessError);
      throw new PushKitManagerError(pushKitErrorMessage('获取 Push token', code), code);
    }
  }
}
