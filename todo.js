// To-do list for the app's own wishlist (features to build, things to check), opened from
// the home page. Kept in the sync store's "__todo__" record, so Claude can add to it too:
// entries { id, text, done, t } (t: when added, ms; done: false or when ticked off, ms).
const TODO_KEY = '__todo__';
const TODO_CACHE = 'spanish-todo';
const TODO_STORE_URL = 'https://script.google.com/macros/s/AKfycbx30d0mWQenHRSmE3i0KTvG0rCg9cxbWiLuT_XlLxYAFk4hGHdXikoB1SGx-t5QPQsg/exec';

let todoItems = (() => { try { return JSON.parse(localStorage.getItem(TODO_CACHE)) || []; } catch { return []; } })();

async function fetchTodos() {
  const res = await fetch(TODO_STORE_URL + '?t=' + Date.now(), { cache: 'no-store' });
  const data = await res.json();
  return (data?.[TODO_KEY]?.reviews || []).filter(x => x && x.id && typeof x.text === 'string');
}

async function saveTodos(change) {
  // Show the change at once, then save it onto the store's latest copy (read, change,
  // write), which keeps anything added elsewhere meanwhile
  todoItems = change(todoItems);
  localStorage.setItem(TODO_CACHE, JSON.stringify(todoItems));
  renderTodos();
  try {
    const items = change(await fetchTodos());
    const body = [{ word: TODO_KEY, reviews: items, lastReview: new Date().toISOString().slice(0, 10), retired: false }];
    await fetch(TODO_STORE_URL, { method: 'POST', headers: { 'Content-Type': 'text/plain' }, body: JSON.stringify(body) });
    todoItems = items;
    localStorage.setItem(TODO_CACHE, JSON.stringify(items));
    renderTodos();
  } catch (e) {
    console.warn('To do: not saved', e);
  }
}

function todoStyle() {
  if (document.getElementById('todo-style')) return;
  const st = document.createElement('style');
  st.id = 'todo-style';
  st.textContent = `
    .todo-backdrop { position: fixed; inset: 0; background: rgba(0,0,0,0.55); display: none; align-items: flex-start;
      justify-content: center; padding: 60px 16px 16px; z-index: 950; }
    .todo-backdrop.visible { display: flex; }
    .todo-panel { background: #16213e; color: #e4e4e4; border-radius: 14px; padding: 16px; width: 100%; max-width: 420px;
      max-height: 80vh; overflow: auto; box-shadow: 0 8px 30px rgba(0,0,0,0.5);
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif; }
    .todo-panel h2 { font-size: 17px; margin-bottom: 10px; display: flex; justify-content: space-between; align-items: center; }
    .todo-panel h2 button { background: none; border: none; color: #8888aa; font-size: 20px; cursor: pointer; }
    .todo-item { display: flex; gap: 10px; align-items: flex-start; padding: 8px 0; border-bottom: 1px solid rgba(255,255,255,0.07); font-size: 14px; line-height: 1.4; }
    .todo-item input { margin-top: 3px; width: 18px; height: 18px; flex-shrink: 0; }
    .todo-item span { flex: 1; }
    .todo-item.done span { opacity: 0.45; text-decoration: line-through; }
    .todo-item .del { background: none; border: none; color: #8888aa; cursor: pointer; font-size: 16px; padding: 0 4px; }
    .todo-add { display: flex; gap: 8px; margin-top: 12px; }
    .todo-add input { flex: 1; padding: 8px 10px; border-radius: 8px; border: 1px solid #1d4f8a; background: #0f3460; color: #e4e4e4; font-size: 14px; }
    .todo-add button { padding: 8px 12px; border-radius: 8px; border: none; background: #e94560; color: #fff; font-size: 14px; }
    .todo-done-title { font-size: 12px; opacity: 0.6; margin-top: 14px; }`;
  document.head.appendChild(st);
}

function renderTodos() {
  const btn = document.getElementById('todo-btn');
  const open = todoItems.filter(x => !x.done).length;
  if (btn) btn.textContent = `☑ To do (${open})`;
  const list = document.getElementById('todo-list');
  if (!list) return;
  list.innerHTML = '';
  const row = x => {
    const div = document.createElement('div');
    div.className = 'todo-item' + (x.done ? ' done' : '');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = !!x.done;
    cb.onchange = () => saveTodos(items => items.map(y => y.id === x.id ? { ...y, done: cb.checked ? Date.now() : false } : y));
    const span = document.createElement('span');
    span.textContent = x.text;
    const del = document.createElement('button');
    del.className = 'del';
    del.textContent = '×';
    del.title = 'Delete';
    del.onclick = () => { if (confirm('Delete this item?')) saveTodos(items => items.filter(y => y.id !== x.id)); };
    div.append(cb, span, del);
    return div;
  };
  const pending = todoItems.filter(x => !x.done).sort((a, b) => a.t - b.t);
  const done = todoItems.filter(x => x.done).sort((a, b) => b.done - a.done);
  if (!pending.length) list.append(Object.assign(document.createElement('div'), { className: 'todo-done-title', textContent: 'Nothing to do.' }));
  pending.forEach(x => list.append(row(x)));
  if (done.length) {
    list.append(Object.assign(document.createElement('div'), { className: 'todo-done-title', textContent: 'Done' }));
    done.forEach(x => list.append(row(x)));
  }
}

function openTodos() {
  todoStyle();
  let back = document.getElementById('todo-backdrop');
  if (!back) {
    back = document.createElement('div');
    back.id = 'todo-backdrop';
    back.className = 'todo-backdrop';
    back.innerHTML = `<div class="todo-panel" role="dialog" aria-labelledby="todo-title">
        <h2><span id="todo-title">To do</span><button aria-label="Close" id="todo-close">×</button></h2>
        <div id="todo-list"></div>
        <form class="todo-add" id="todo-add"><input id="todo-new" placeholder="Add an item" autocomplete="off"><button>Add</button></form>
      </div>`;
    document.body.append(back);
    back.onclick = e => { if (e.target === back) back.classList.remove('visible'); };
    back.querySelector('#todo-close').onclick = () => back.classList.remove('visible');
    back.querySelector('#todo-add').onsubmit = e => {
      e.preventDefault();
      const inp = document.getElementById('todo-new');
      const text = inp.value.trim();
      if (!text) return;
      inp.value = '';
      const item = { id: 'td' + Date.now().toString(36), text, done: false, t: Date.now() };
      saveTodos(items => items.some(y => y.id === item.id) ? items : [...items, item]);
    };
  }
  back.classList.add('visible');
  renderTodos();
}

// Count on the button right away, then from the store
renderTodos();
fetchTodos().then(items => {
  todoItems = items;
  localStorage.setItem(TODO_CACHE, JSON.stringify(items));
  renderTodos();
}).catch(() => {});
