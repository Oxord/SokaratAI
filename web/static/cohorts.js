(() => {
  'use strict';

  const content = document.getElementById('cohort-content');
  const status = document.getElementById('cohort-status');
  const base = '/api/cohorts';
  const names = {
    not_started: 'Не начато',
    in_progress: 'В процессе',
    partial: 'Пройдено частично',
    completed: 'Завершено',
  };

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === false || value == null) continue;
      node.setAttribute(key, value === true ? '' : String(value));
    }
    for (const child of children.flat()) {
      if (child == null) continue;
      node.append(child instanceof Node ? child : String(child));
    }
    return node;
  }

  async function api(path = '', method = 'GET', body) {
    const response = await fetch(base + path, {
      method,
      credentials: 'same-origin',
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    const result = await response.json();
    if (!response.ok) {
      const error = new Error(typeof result.error === 'string' ? result.error : 'Проверь введённые данные.');
      error.status = response.status;
      throw error;
    }
    return result;
  }

  async function run(control, operation) {
    if (control.disabled) return;
    control.disabled = true;
    status.textContent = 'Выполняю…';
    try {
      status.textContent = await operation() || '';
    } catch (error) {
      status.textContent = error.message;
    } finally {
      control.disabled = false;
    }
  }

  function action(label, handler, className = 'btn btn-ghost btn-sm') {
    const button = el('button', { type: 'button', class: className }, label);
    button.addEventListener('click', () => run(button, handler));
    return button;
  }

  function form(label, field, submitText, handler, extras = []) {
    const submit = el('button', { type: 'submit', class: 'btn btn-primary btn-sm' }, submitText);
    const element = el('form', { class: 'stack' }, el('label', {}, label, field), extras, submit);
    element.addEventListener('submit', (event) => {
      event.preventDefault();
      run(submit, handler);
    });
    return element;
  }

  function focusTitle() {
    document.getElementById('cohort-title').focus();
  }

  function joinForm() {
    const code = el('input', { required: true, maxlength: 48, autocomplete: 'off' });
    const consent = el('input', { type: 'checkbox', required: true });
    const agree = el('label', { class: 'cohort-consent' },
      consent, 'Согласен включать мои результаты по заданиям в обезличенную статистику этой группы.');
    return el('section', { class: 'panel stack' },
      el('h2', {}, 'Вступить в группу'),
      form('Код приглашения', code, 'Вступить', async () => {
        const group = await api('/join', 'POST', { code: code.value, share_aggregates: consent.checked });
        await refresh();
        focusTitle();
        return 'Ты в группе «' + group.name + '».';
      }, [agree]));
  }

  function assignmentCard(assignment) {
    const start = assignment.interview_id
      ? el('a', { class: 'btn btn-primary btn-sm', href: '/#/interview/' + assignment.interview_id },
        'Продолжить')
      : action(assignment.status === 'completed' ? 'Повторить тренировку' : 'Начать тренировку', async () => {
        const result = await api('/assignments/' + assignment.id + '/start', 'POST');
        location.href = '/#/interview/' + result.id;
      }, 'btn btn-primary btn-sm');
    return el('article', { class: 'cohort-item' },
      el('h4', {}, assignment.title),
      el('p', { class: 'muted' }, assignment.role + ' · ' + assignment.level + ' · ' + names[assignment.status]),
      el('div', { class: 'row' }, start,
        assignment.report_id ? el('a', { href: '/#/saved/' + assignment.report_id }, 'Мой отчёт') : null));
  }

  function membership(group) {
    return el('article', { class: 'panel stack' },
      el('h3', {}, group.name),
      el('p', { class: 'muted' }, group.organization + (group.demo ? ' · Демонстрация' : '')),
      group.assignments.length ? group.assignments.map(assignmentCard)
        : el('p', { class: 'muted' }, 'Пока нет назначенных тренировок.'),
      action('Выйти из группы', async () => {
        if (!window.confirm('Выйти из группы? Результаты перестанут учитываться в её статистике.')) return;
        await api('/groups/' + group.id + '/membership', 'DELETE');
        await refresh();
        focusTitle();
        return 'Ты вышел из группы.';
      }, 'btn btn-plain btn-sm'));
  }

  const range = (band) => band.join('–') + '%';

  function metricsPanel(assignment, minimum) {
    const m = assignment.metrics;
    const trend = {
      up: 'Результат группы вырос',
      down: 'Результат группы снизился',
      stable: 'Результат группы изменился менее чем на 10 п.п.',
    };
    return el('article', { class: 'cohort-item' },
      el('h4', {}, assignment.title),
      m ? el('div', {},
        el('p', {}, 'Диапазон среднего результата ' + range(m.score_band) + '.'),
        el('p', {}, trend[m.trend] || 'Для динамики пока мало повторных тренировок.'),
        el('p', {}, 'Доля участников, ответивших по теме'),
        el('ul', {}, m.skills.map((skill) => el('li', {}, skill.name + ' · ' +
          (skill.coverage_band ? range(skill.coverage_band) : 'мало данных для публикации')))))
        : el('p', { class: 'muted' }, 'Статистика появится после полных тренировок от ' + minimum + ' участников.'));
  }

  function mentorGroup(group, plans) {
    const url = '/groups/' + group.id;
    const details = el('div', { class: 'stack' });
    const inviteOutput = el('p', { class: 'cohort-invite', role: 'status' });
    const heading = el('h3', { tabindex: '-1' }, group.name);

    async function refreshStats() {
      const data = await api(url + '/stats');
      const invite = data.invite;
      details.replaceChildren(
        el('p', { class: 'muted' }, 'Участников ' + data.members),
        el('p', { class: 'muted' }, invite ? ('Код действует до ' +
          new Date(invite.expires_at * 1000).toLocaleString('ru-RU') +
          '. Осталось вступлений ' + invite.remaining + '.') : 'Активного кода нет.'),
        data.assignments.length
          ? el('div', { class: 'stack' }, data.assignments.map((assignment) => metricsPanel(assignment, data.min_participants)))
          : el('p', { class: 'muted' }, 'В группе пока нет заданий.'));
    }

    const title = el('input', { required: true, maxlength: 80 });
    const select = el('select', {}, plans.map((plan) => el('option', { value: plan.id }, plan.label)));
    return el('article', { class: 'cohort-item stack' },
      heading,
      el('div', { class: 'row' },
        action('Обновить статистику', async () => {
          await refreshStats();
          heading.focus();
        }),
        action('Выпустить код', async () => {
          const invite = await api(url + '/invite', 'POST', {});
          inviteOutput.textContent = 'Код приглашения ' + invite.code + '. Скопируй его для участников.';
          await refreshStats();
        }),
        action('Отозвать код', async () => {
          await api(url + '/invite', 'DELETE');
          inviteOutput.textContent = '';
          await refreshStats();
          return 'Код отозван.';
        }, 'btn btn-plain btn-sm')),
      inviteOutput, details,
      form('Название задания', title, 'Назначить тренировку', async () => {
        await api(url + '/assignments', 'POST', { title: title.value, plan_id: select.value });
        title.value = '';
        await refreshStats();
        return 'Тренировка назначена.';
      }, [el('label', {}, 'Набор вопросов', select)]));
  }

  function organization(org, plans) {
    const name = el('input', { required: true, maxlength: 80 });
    return el('article', { class: 'panel stack' },
      el('h3', {}, org.name),
      org.demo ? el('p', { class: 'muted' }, 'Демонстрационная организация') : null,
      org.groups.length ? org.groups.map((group) => mentorGroup(group, plans))
        : el('p', { class: 'muted' }, 'Пока нет групп.'),
      form('Название группы', name, 'Создать группу', async () => {
        const group = await api('/groups', 'POST', { name: name.value, organization_id: org.id });
        await refresh();
        focusTitle();
        return 'Группа «' + group.name + '» создана.';
      }));
  }

  async function refresh() {
    const dashboard = await api();
    content.replaceChildren(
      joinForm(),
      el('section', { class: 'stack' }, el('h2', {}, 'Мои тренировки'),
        dashboard.memberships.length ? dashboard.memberships.map(membership)
          : el('p', { class: 'muted' }, 'Ты ещё не состоишь в учебной группе.')),
      dashboard.organizations.length
        ? el('section', { class: 'stack' }, el('h2', {}, 'Группы наставника'),
          dashboard.organizations.map((org) => organization(org, dashboard.plans)))
        : '');
  }

  refresh().then(() => { status.textContent = ''; }).catch((error) => {
    if (error.status === 401) {
      status.textContent = 'Войди в аккаунт, чтобы открыть группы.';
      content.replaceChildren(el('a', { class: 'btn btn-primary', href: '/#/login' }, 'Войти в Сократ'));
    } else {
      status.textContent = error.message;
      content.replaceChildren(action('Повторить загрузку', refresh));
    }
  });
})();
