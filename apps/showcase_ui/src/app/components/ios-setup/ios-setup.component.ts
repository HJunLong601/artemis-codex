import { HttpClient } from '@angular/common/http';
import { Component, DestroyRef, computed, inject, signal } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { timeout } from 'rxjs';

import { TranslatePipe } from '../../core/i18n/translate.pipe';
import { SystemService } from '../../services/system.service';

interface SetupCheck {
  id: string;
  title: string;
  status: 'pass' | 'warn' | 'fail' | 'skipped';
  summary: string;
  steps: string[];
  commands: string[];
  documentation?: string;
}

interface IosConfig {
  driver: 'device-hub' | 'appium';
  team_id: string;
  bundle_id: string;
  env_path: string;
  version: string;
  active_configuration?: Pick<IosConfig, 'driver' | 'team_id' | 'bundle_id'>;
}

interface ConnectionResult {
  ok: boolean;
  screenshot_bytes: number;
  element_count: number;
  configuration?: Pick<IosConfig, 'driver' | 'team_id' | 'bundle_id'>;
}

@Component({
  selector: 'app-ios-setup',
  standalone: true,
  imports: [FormsModule, TranslatePipe],
  templateUrl: './ios-setup.component.html',
  styleUrl: './ios-setup.component.scss'
})
export class IosSetupComponent {
  readonly system = inject(SystemService);
  private readonly http = inject(HttpClient);
  private readonly destroy = inject(DestroyRef);
  readonly checks = computed<SetupCheck[]>(() => this.system.deviceProbe()?.metadata?.['setup_checks'] ?? []);
  readonly config = signal<IosConfig | null>(null);
  readonly driver = signal<'device-hub' | 'appium'>('device-hub');
  readonly teamId = signal('');
  readonly bundleId = signal('');
  readonly saving = signal(false);
  readonly verifying = signal(false);
  readonly message = signal('');
  readonly copied = signal('');
  private readonly verifiedKey = signal('');
  readonly verification = signal<ConnectionResult | null>(null);
  readonly activeConfiguration = computed<Pick<IosConfig, 'driver' | 'team_id' | 'bundle_id'> | null>(() =>
    this.system.deviceProbe()?.metadata?.['configuration'] ?? this.config()?.active_configuration ?? this.config());
  readonly dirty = computed(() => {
    const config = this.config();
    const active = this.activeConfiguration();
    return !!config && (config.driver !== this.driver() || config.team_id !== this.teamId().trim() || config.bundle_id !== this.bundleId().trim()
      || !!active && (config.driver !== active.driver || config.team_id !== active.team_id || config.bundle_id !== active.bundle_id));
  });
  readonly connectionKey = computed(() => JSON.stringify([
    this.system.activeDevice()?.serial, this.activeConfiguration()?.driver, this.activeConfiguration()?.team_id, this.activeConfiguration()?.bundle_id
  ]));
  readonly verified = computed(() => !!this.verification()?.ok && this.verifiedKey() === this.connectionKey() && this.system.isDeviceReady() && !this.dirty());
  readonly canVerify = computed(() => this.system.isDeviceReady() && !!this.system.activeDevice()?.serial && !!this.config() && !this.dirty() && !this.saving() && !this.verifying());
  readonly statusLabels = { pass: '已通过', warn: '需要确认', fail: '需要处理', skipped: '当前驱动无需此项' };

  constructor() { this.reload(); }

  reload(): void {
    this.http.get<IosConfig>('/api/system/ios/config').pipe(takeUntilDestroyed(this.destroy)).subscribe({
      next: config => this.applyConfig(config),
      error: () => this.message.set('无法加载 iOS 配置，请通过本机后台重试。')
    });
  }

  private applyConfig(config: IosConfig): void {
    this.config.set(config);
    this.driver.set(config.driver);
    this.teamId.set(config.team_id);
    this.bundleId.set(config.bundle_id);
  }

  save(): void {
    if (!this.config() || this.saving() || this.verifying()) return;
    this.saving.set(true);
    this.message.set('');
    this.http.put<IosConfig>('/api/system/ios/config', {
      driver: this.driver(), team_id: this.teamId().trim(), bundle_id: this.bundleId().trim(), version: this.config()!.version
    }, { headers: { 'X-Artemis-iOS-Intent': 'configure' } }).pipe(takeUntilDestroyed(this.destroy)).subscribe({
      next: config => {
        this.applyConfig(config);
        this.saving.set(false);
        this.verifiedKey.set('');
        this.message.set('配置已保存，当前后台新建连接立即使用此配置。其他终端或 IDE 请重启 ARTEMIS 服务。');
        this.refresh();
      },
      error: error => {
        this.saving.set(false);
        this.message.set(error.status === 409 ? '环境配置已更新，请重新加载后再保存。' : '保存失败，请检查 Team ID 和 WDA Bundle ID，以及配置目录权限。');
      }
    });
  }

  refresh(): void {
    this.system.fetchReadiness(false, true).pipe(takeUntilDestroyed(this.destroy)).subscribe({
      error: () => this.message.set('iOS 检查暂时失败，请检查后台日志后重试。')
    });
  }

  verify(): void {
    if (!this.canVerify()) return;
    const key = this.connectionKey();
    const serial = this.system.activeDevice()!.serial;
    this.verifying.set(true);
    this.verification.set(null);
    this.verifiedKey.set('');
    this.message.set('正在建立设备连接，首次启动 WDA 可能需要几分钟，请保持手机解锁。');
    this.http.post<ConnectionResult>('/api/system/ios/verify', {
      device_serial: serial
    }, { headers: { 'X-Artemis-iOS-Intent': 'verify' } }).pipe(timeout(290000), takeUntilDestroyed(this.destroy)).subscribe({
      next: result => {
        this.verifying.set(false);
        this.verification.set(result);
        const actual = result.configuration;
        const verifiedKey = actual ? JSON.stringify([serial, actual.driver, actual.team_id, actual.bundle_id]) : key;
        this.verifiedKey.set(verifiedKey);
        if (verifiedKey !== this.connectionKey()) {
          this.message.set('设备或配置已切换，请重新验证连接。');
          return;
        }
        this.message.set(result.ok ? '设备连接验证通过，已读取当前画面。' : '未取得完整设备画面或控件，请完成向导步骤后重试。');
      },
      error: error => {
        this.verifying.set(false);
        const detail = error?.error?.detail;
        this.message.set(typeof detail === 'string' ? detail : detail?.message || '设备连接验证失败，请检查 Xcode 中的 WDA 运行结果和手机授权。');
      }
    });
  }

  async copy(command: string): Promise<void> {
    try {
      await navigator.clipboard.writeText(command);
      this.copied.set(command);
    } catch { this.message.set('复制失败，请选择命令手动复制。'); }
  }
}
