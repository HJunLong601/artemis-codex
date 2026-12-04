import { provideHttpClient, withXhr } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { LANGUAGE_ENVIRONMENT } from '../../core/i18n/i18n.service';
import { CacheExplorationComponent, ExplorationTask } from './cache-exploration.component';

describe('Safe cache exploration', () => {
  let fixture: ComponentFixture<CacheExplorationComponent>;
  let component: CacheExplorationComponent;
  let http: HttpTestingController;
  const base = '/api/system/visual-cache/exploration';
  const task = (status = 'running'): ExplorationTask => ({
    id: 'task-one', status, reason: '', phase: 'learning', version: 1, updated_at: 1, created_at: 1,
    config: { device_serial: 'android:test-device', package: 'org.example.app', duration_minutes: 5, max_steps: 10, max_tokens: 50000 },
    elapsed_ms: 1000, steps: 2, tokens: 300, unsettled: 0, reserved_tokens: 0,
    blocked_actions: 0, page_counts: {}, token_sources: { learning: 300 }
  });
  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [CacheExplorationComponent],
      providers: [
        provideHttpClient(withXhr()), provideHttpClientTesting(),
        // 这些断言核对中文界面，固定测试语言以免受浏览器偏好影响。
        { provide: LANGUAGE_ENVIRONMENT, useValue: { languages: ['zh-CN'] } },
      ],
    });
    fixture = TestBed.createComponent(CacheExplorationComponent);
    component = fixture.componentInstance; http = TestBed.inject(HttpTestingController);
    http.expectOne(`${base}/tasks`).flush({ items: [] });
  });
  afterEach(() => http.verify());

  /** 从默认收起状态点击展开按钮，返回实际渲染出来的任务详情供断言使用。 */
  function expandTaskDetails(): HTMLElement {
    fixture.detectChanges();
    const host: HTMLElement = fixture.nativeElement;
    const toggle = host.querySelector<HTMLButtonElement>('button[aria-controls="cache-exploration-content"]')!;
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    toggle.click();
    fixture.detectChanges();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    return host.querySelector<HTMLElement>('#cache-exploration-content')!;
  }

  it('does not start until target, finite budgets and screenshot consent are valid', () => {
    component.capabilities.set({enabled: true, routes: {}, limits: {}});
    component.serial = 'android:test-device'; component.package = 'org.example.app';
    component.apps.set([{package: 'org.example.app', name: 'Test App'}]);
    component.duration = 5; component.steps = 10; component.tokens = 50000;
    component.unlimitedSteps = false; component.unlimitedTokens = false;
    component.start(); http.expectNone(`${base}/tasks`);
    component.confirmed = true;
    component.steps = 0; component.start(); http.expectNone(`${base}/tasks`);
    component.steps = 10; component.start();
    const request = http.expectOne(`${base}/tasks`);
    expect(request.request.method).toBe('POST');
    expect(request.request.headers.get('X-Artemis-Cache-Intent')).toBe('exploration');
    expect(request.request.body.confirm_model_call).toBeTrue();
    request.flush(task('starting'));
    http.expectOne(`${base}/tasks`).flush({items: [task('starting')]});
    http.expectOne(`${base}/tasks/task-one/pages?offset=0&limit=25`).flush({items: []});
    expect(component.confirmed).toBeFalse();
  });

  it('reload reads tasks without automatically resuming', () => {
    component.refresh(); http.expectOne(`${base}/tasks`).flush({items: [task('paused')]});
    http.expectOne(`${base}/tasks/task-one/pages?offset=0&limit=25`).flush({items: []});
    http.expectNone(`${base}/tasks/task-one/resume`);
    expect(component.resumable(component.task()!)).toBeTrue();
    expect(component.task()!.tokens).toBe(300);
  });

  it('has no continue control for terminal tasks and discloses unknown usage', () => {
    const stopped = task('stopped');
    component.tasks.set([stopped]); component.selected.set(stopped.id);
    const details = expandTaskDetails();
    // 先确认终态已显示，再检查继续按钮，避免空面板也通过断言。
    expect(details.querySelector('.task-summary strong')?.textContent).toBe('已停止');
    expect(details.textContent).not.toContain('继续（保留累计预算）');
    const paused = {...task('paused'), unsettled: 1};
    component.tasks.set([paused]); fixture.detectChanges();
    expect(details.textContent).not.toContain('继续（保留累计预算）');
    expect(details.querySelector('.budgets')?.textContent).toContain('用量暂不可确认');
  });

  it('a stop requires confirmation and never resets the cumulative budget', () => {
    const current = task(); component.tasks.set([current]); component.selected.set(current.id);
    const details = expandTaskDetails();
    const stop = Array.from(details.querySelectorAll('button')).find(b => b.textContent?.trim() === '停止')!;
    stop.click(); fixture.detectChanges();
    http.expectNone(`${base}/tasks/task-one/stop`);
    // 首次点击只显示确认区，只有点击其中的确认按钮才应发送停止请求。
    const confirmation = details.querySelector<HTMLElement>('[role="group"]')!;
    expect(confirmation.textContent).toContain('停止后本任务不能继续');
    const confirmStop = Array.from(confirmation.querySelectorAll('button')).find(b => b.textContent?.trim() === '确认停止')!;
    confirmStop.click();
    const request = http.expectOne(`${base}/tasks/task-one/stop`);
    expect(request.request.method).toBe('POST');
    expect(request.request.body).toEqual({});
    request.flush({...current, status: 'stopping'});
    http.expectOne(`${base}/tasks`).flush({items: [{...current, status: 'stopping'}]});
    http.expectOne(`${base}/tasks/task-one/pages?offset=0&limit=25`).flush({items: []});
    expect(component.task()!.tokens).toBe(300);
  });

  it('preserves last known state on polling error and does not expose raw errors', () => {
    component.tasks.set([task()]); component.selected.set('task-one');
    component.refresh(); http.expectOne(`${base}/tasks`).flush({detail: 'PRIVATE'}, {status: 503, statusText: 'Unavailable'});
    expect(component.stale()).toBeTrue();
    expect(component.task()!.steps).toBe(2);
    expect(component.message()).not.toContain('PRIVATE');
  });

  it('defaults to time-only control and sends null instead of a disguised numeric limit', () => {
    component.capabilities.set({enabled: true, routes: {}, limits: {}});
    component.serial = 'android:test-device'; component.package = 'org.example.app';
    component.apps.set([{package: 'org.example.app', name: 'Test App'}]);
    component.confirmed = true;
    expect(component.unlimitedSteps && component.unlimitedTokens).toBeTrue();
    expect(component.valid()).toBeFalse(); // Time is always mandatory.
    component.duration = 1;
    expect(component.valid()).toBeTrue();
    component.start();
    const request = http.expectOne(`${base}/tasks`);
    expect(request.request.body.max_steps).toBeNull();
    expect(request.request.body.max_tokens).toBeNull();
    expect(request.request.body.duration_minutes).toBe(1);
    request.flush(task('starting'));
    http.expectOne(`${base}/tasks`).flush({items: []});
  });

  it('shows unlimited counters while retaining known cumulative usage', () => {
    const unlimited = {...task(), config: {...task().config, max_steps: null, max_tokens: null}};
    component.tasks.set([unlimited]); component.selected.set(unlimited.id);
    const details = expandTaskDetails();
    // 分别核对步数和 Token 的“累计值 / 上限”，避免误匹配到时长中的 300 秒。
    const counters = Array.from(details.querySelectorAll('.budgets strong'), value => value.textContent?.trim());
    expect(counters).toContain('2 / 不限制');
    expect(counters).toContain('300 / 不限制');
  });

  for (const width of [240, 320, 390, 780, 1280]) {
    it(`fits long budget values in ${width}px`, () => {
      component.tasks.set([{...task(), tokens: 123456789012345}]); component.selected.set('task-one');
      fixture.detectChanges();
      const host = fixture.nativeElement as HTMLElement;
      host.style.display = 'block'; host.style.width = `${width}px`;
      const cards = Array.from(host.querySelectorAll('.budgets article')) as HTMLElement[];
      for (const card of cards) expect(card.scrollWidth).toBeLessThanOrEqual(card.clientWidth + 1);
      expect(host.scrollWidth).toBeLessThanOrEqual(host.clientWidth + 1);
    });
  }

  for (const width of [240, 390, 780, 1280]) {
    it(`keeps configuration and unlimited controls within a ${width}px container`, () => {
      component.open.set(true);
      component.capabilities.set({enabled: true, routes: {operator: {provider: 'codex', model: 'a-very-long-model-name-without-spaces-for-layout-verification'}}, limits: {}});
      fixture.detectChanges();
      const host = fixture.nativeElement as HTMLElement;
      host.style.display = 'block'; host.style.width = `${width}px`;
      expect(host.scrollWidth).toBeLessThanOrEqual(host.clientWidth + 1);
      for (const field of Array.from(host.querySelectorAll('.fields > *')) as HTMLElement[]) {
        expect(field.scrollWidth).toBeLessThanOrEqual(field.clientWidth + 1);
      }
    });
  }
});
