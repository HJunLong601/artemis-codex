import { provideHttpClient, withXhr } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';

import { SystemService } from '../../services/system.service';
import { IosSetupComponent } from './ios-setup.component';

describe('iOS setup wizard', () => {
  let fixture: ComponentFixture<IosSetupComponent>;
  let component: IosSetupComponent;
  let http: HttpTestingController;
  let system: SystemService;
  const config = { driver: 'appium', team_id: 'ABCDE12345', bundle_id: 'com.test.WDA', version: 'a'.repeat(64), env_path: '/user/.artemis/.env' };
  const ready = () => ({
    device_platform: 'ios' as const, overall_ready: true, blocker_count: 1, passed_blocker_count: 1, timestamp: 1,
    active_device: { serial: 'PHONE-1', state: 'ready', model: 'iPhone', product: null, android_version: null, screen_resolution: null, is_locked: null, is_emulator: false },
    probes: [{ id: 'ios_device_driver', category: 'device' as const, title: 'iOS', status: 'pass' as const, is_blocker: true,
      summary: 'Ready', description: 'Ready', actions: [], metadata: { setup_checks: [
        { id: 'profile', title: 'WDA 描述文件', status: 'warn', summary: '需要签名', steps: ['在 Xcode 中选择开发团队'], commands: ['appium driver run xcuitest open-wda'] }
      ] } }]
  });

  beforeEach(() => {
    TestBed.configureTestingModule({ imports: [IosSetupComponent], providers: [
      provideHttpClient(withXhr()), provideHttpClientTesting()
    ] });
    system = TestBed.inject(SystemService);
    system.stopAutoPolling();
    system.devicePlatform.set('ios');
    system.readinessReport.set(ready());
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(IosSetupComponent);
    component = fixture.componentInstance;
    http.expectOne('/api/system/ios/config').flush(config);
    fixture.detectChanges();
  });
  afterEach(() => { fixture.destroy(); http.verify(); });

  it('renders the blocking step with a concrete command and Xcode instruction', () => {
    expect(fixture.nativeElement.textContent).toContain('WDA 描述文件');
    expect(fixture.nativeElement.textContent).toContain('appium driver run xcuitest open-wda');
    expect(fixture.nativeElement.textContent).toContain('Xcode');
  });

  it('saves only iOS configuration with a revision and refreshes diagnosis', () => {
    component.bundleId.set('com.other.WDA');
    component.save();
    const request = http.expectOne('/api/system/ios/config');
    expect(request.request.method).toBe('PUT');
    expect(request.request.body.bundle_id).toBe('com.other.WDA');
    expect(request.request.body.version).toBe(config.version);
    request.flush({ ...config, bundle_id: 'com.other.WDA' });
    http.expectOne(req => req.url === '/api/system/readiness' && req.params.get('device_platform') === 'ios').flush(ready());
    expect(component.dirty()).toBeFalse();
  });

  it('verifies the selected device only on an explicit action and invalidates stale success', () => {
    component.verify();
    const request = http.expectOne('/api/system/ios/verify');
    expect(request.request.body.device_serial).toBe('PHONE-1');
    expect(request.request.headers.get('X-Artemis-iOS-Intent')).toBe('verify');
    request.flush({ ok: true, screenshot_bytes: 1500, element_count: 12 });
    expect(component.verified()).toBeTrue();
    system.readinessReport.set({ ...ready(), active_device: { ...ready().active_device, serial: 'PHONE-2' } });
    expect(component.verified()).toBeFalse();
  });

  it('keeps config drafts and explains revision conflicts', () => {
    component.teamId.set('OTHER12345');
    component.save();
    http.expectOne('/api/system/ios/config').flush({}, { status: 409, statusText: 'Conflict' });
    expect(component.teamId()).toBe('OTHER12345');
    expect(component.saving()).toBeFalse();
    expect(component.message()).toContain('重新加载');
  });

  it('invalidates verification after another page changes the running configuration', () => {
    component.verify();
    http.expectOne('/api/system/ios/verify').flush({ ok: true, screenshot_bytes: 1500, element_count: 12, configuration: config });
    expect(component.verified()).toBeTrue();
    const changed = { ...config, team_id: 'OTHER12345', version: 'b'.repeat(64) };
    const report = ready();
    system.readinessReport.set({ ...report, probes: [{ ...report.probes[0], metadata: { ...report.probes[0].metadata, configuration: changed } }] });
    expect(component.verified()).toBeFalse();
    expect(component.canVerify()).toBeFalse();
    component.reload();
    http.expectOne('/api/system/ios/config').flush({ ...changed, active_configuration: changed });
    expect(component.dirty()).toBeFalse();
    expect(component.canVerify()).toBeTrue();
  });

  it('requires applying an externally edited file before verifying it', () => {
    const changed = { ...config, team_id: 'OTHER12345', version: 'b'.repeat(64) };
    component.reload();
    http.expectOne('/api/system/ios/config').flush({ ...changed, active_configuration: config });
    expect(component.teamId()).toBe('OTHER12345');
    expect(component.dirty()).toBeTrue();
    expect(component.canVerify()).toBeFalse();
    component.verify();
    http.expectNone('/api/system/ios/verify');
    component.save();
    http.expectOne('/api/system/ios/config').flush({ ...changed, active_configuration: changed });
    http.expectOne(req => req.url === '/api/system/readiness').flush(ready());
    expect(component.dirty()).toBeFalse();
  });
});
