const $ = (selector) => document.querySelector(selector);
const topicList = $('#topicList');
const messagesEl = $('#messages');
const scroller = $('#chatScroller');
let appState = { api_version: 0, topics: [], conversations: [], configured: false, feedback: {} };
let activeConversation = null;
let viewRevision = 0;
let suggestionCycle = 0;
let sending = false;
const openTopics = new Set();

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}

async function api(path, body) {
  const response = await fetch(path, body ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)} : {});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function showError(message) {
  const old = $('.error-toast'); if (old) old.remove();
  const toast = document.createElement('div'); toast.className = 'error-toast'; toast.textContent = message;
  document.body.append(toast); setTimeout(() => toast.remove(), 7500);
}
function outdatedServerMessage() {
  return 'This page is connected to an older server. Close that server, run Start Research Companion.cmd from final_project, then open the address printed in its terminal.';
}
function managementApiReady() {
  if (appState.api_version >= 4) return true;
  showError(outdatedServerMessage());
  return false;
}

function updateConnection() {
  const pill = $('#connectionPill');
  const currentServer = appState.api_version >= 4;
  pill.classList.toggle('ready', currentServer && appState.configured);
  pill.innerHTML = `<i></i>${!currentServer ? 'Restart server' : appState.configured ? 'Research connected' : 'Setup needed'}`;
}

function nextSuggestionCycle() {
  try {
    suggestionCycle = Number(localStorage.getItem('researchSuggestionCycle') || 0) + 1;
    localStorage.setItem('researchSuggestionCycle', String(suggestionCycle));
  } catch { suggestionCycle++; }
  return suggestionCycle;
}

function renderSuggestions() {
  const topics = appState.topics || [];
  const conversations = appState.conversations || [];
  const scores = new Map(topics.map(topic => [topic.id, { count: 0, positive: 0, latest: '' }]));
  for (const conversation of conversations) {
    if (!conversation.topic_id || !scores.has(conversation.topic_id)) continue;
    const score = scores.get(conversation.topic_id);
    score.count++;
    if (conversation.updated_at > score.latest) score.latest = conversation.updated_at;
  }
  for (const [key, rating] of Object.entries(appState.feedback || {})) {
    const topicId = Number(key.split(':')[1]);
    if (rating?.last_rating === 1 && scores.has(topicId)) scores.get(topicId).positive++;
  }
  // Include nested-topic activity when ranking broader interests.
  for (const topic of topics) {
    if (!topic.parent_id || !scores.has(topic.parent_id)) continue;
    const child = scores.get(topic.id), parent = scores.get(topic.parent_id);
    parent.count += child.count;
    parent.positive += child.positive;
    if (child.latest > parent.latest) parent.latest = child.latest;
  }

  const candidates = topics
    .map(topic => ({ name: topic.name, score: scores.get(topic.id) }))
    .filter(item => item.score.count > 0)
    .sort((a, b) => (b.score.count * 3 + b.score.positive * 0.5) - (a.score.count * 3 + a.score.positive * 0.5) || b.score.latest.localeCompare(a.score.latest));
  const fallbackTopics = ['AI research', 'generative AI', 'AI safety', 'machine learning', 'AI evaluation', 'AI in education'];
  const seen = new Set(candidates.map(item => item.name.trim().toLocaleLowerCase()));
  for (const name of fallbackTopics) {
    const key = name.toLocaleLowerCase();
    if (!seen.has(key)) { candidates.push({ name }); seen.add(key); }
  }
  const start = suggestionCycle % candidates.length;
  const selected = Array.from({ length: 3 }, (_, offset) => candidates[(start + offset) % candidates.length].name);
  const kinds = ['recent', 'learn', 'compare'];
  const templates = {
    recent: name => [`Explore recent ${name}`, `Recent findings and useful sources`, `What are the most recent developments in ${name}? Prioritize credible, recent sources and briefly explain what is new.`],
    learn: name => [`Learn ${name} from the basics`, `Beginner guides, explainers, and videos`, `Find beginner-friendly guides, explainers, and videos that teach ${name} from the basics. Summarize the best starting points.`],
    compare: name => [`Compare views on ${name}`, `Evidence, disagreements, and open questions`, `What are the main perspectives on ${name}? Compare the evidence, explain where credible sources agree or disagree, and note open questions.`],
  };
  document.querySelectorAll('.suggestion').forEach((button, index) => {
    const name = selected[index];
    const prompt = templates[kinds[index]](name);
    const title = name.length > 32 ? `${name.slice(0, 31)}…` : name;
    button.querySelector('.suggestion-title').textContent = prompt[0].replace(name, title);
    button.querySelector('.suggestion-description').textContent = prompt[1];
    button.dataset.prompt = prompt[2];
  });
  const container = $('#suggestions');
  container.classList.add('ready');
  container.setAttribute('aria-hidden', 'false');
}

function renderSidebar() {
  $('#topicCount').textContent = appState.topics.length;
  topicList.replaceChildren();
  const children = new Map();
  for (const topic of appState.topics) {
    const key = topic.parent_id || 0;
    if (!children.has(key)) children.set(key, []);
    children.get(key).push(topic);
  }
  const convsByTopic = new Map();
  for (const conv of appState.conversations) {
    const key = conv.topic_id || 0;
    if (!convsByTopic.has(key)) convsByTopic.set(key, []);
    convsByTopic.get(key).push(conv);
  }
  const conversationCount = (topicId) => (convsByTopic.get(topicId) || []).length + (children.get(topicId) || []).reduce((sum, child) => sum + conversationCount(child.id), 0);
  const makeMenu = (owner, actions) => {
    const wrap = document.createElement('div'); wrap.className = 'row-actions';
    const trigger = document.createElement('button'); trigger.className = 'row-menu-button'; trigger.textContent = '···'; trigger.title = 'More actions'; trigger.setAttribute('aria-label', 'More actions');
    const menu = document.createElement('div'); menu.className = 'action-menu hidden';
    trigger.onclick = event => { event.stopPropagation(); document.querySelectorAll('.action-menu').forEach(other => { if(other!==menu) other.classList.add('hidden'); }); menu.classList.toggle('hidden'); };
    for (const action of actions) {
      const option = document.createElement('button'); option.type = 'button'; option.textContent = action.label;
      if (action.danger) option.classList.add('danger-action');
      option.onclick = event => { event.stopPropagation(); menu.classList.add('hidden'); action.run(owner); };
      menu.append(option);
    }
    wrap.append(trigger,menu); return wrap;
  };
  const renderTopic = (topic, depth=0) => {
    const subtopics = children.get(topic.id) || [];
    const conversations = convsByTopic.get(topic.id) || [];
    const isOpen = openTopics.has(topic.id);
    const group = document.createElement('div'); group.className = 'topic-group';
    const row = document.createElement('div'); row.className = 'topic-row';
    const heading = document.createElement('button'); heading.className = 'topic-heading' + (depth ? ' subtopic' : '');
    const count = conversationCount(topic.id);
    heading.innerHTML = `<span class="chevron">${isOpen ? '⌄' : '›'}</span><span class="topic-name">${esc(topic.name)}</span><span class="topic-subcount">${count || ''}</span>`;
    heading.style.paddingLeft = `${8 + depth*13}px`;
    heading.onclick = () => { isOpen ? openTopics.delete(topic.id) : openTopics.add(topic.id); renderSidebar(); };
    row.append(heading,makeMenu(topic,[{label:'Rename / edit guidance',run:openTopicEditor},{label:'Delete topic',danger:true,run:deleteTopic}]));
    group.append(row);
    if (isOpen) {
      const rows = document.createElement('div'); rows.className = 'conversation-items';
      for (const conv of conversations) {
        const item = document.createElement('div'); item.className = 'conversation-row';
        const button = document.createElement('button'); button.className = 'conversation-item' + (conv.id === activeConversation ? ' selected' : '');
        button.textContent = conv.title; button.title = conv.title; button.onclick = () => loadConversation(conv.id);
        item.append(button,makeMenu(conv,[{label:'Rename / move',run:openConversationEditor},{label:'Delete conversation',danger:true,run:deleteConversation}])); rows.append(item);
      }
      if (!conversations.length && !subtopics.length) {
        const blank = document.createElement('div'); blank.className = 'empty-topics'; blank.textContent = 'No conversations yet'; rows.append(blank);
      }
      group.append(rows);
      for (const child of subtopics) group.append(renderTopic(child, depth+1));
    }
    return group;
  };
  const roots = children.get(0) || [];
  if (roots.length) roots.forEach(topic => topicList.append(renderTopic(topic)));
  else if (!appState.conversations.length) {
    const blank = document.createElement('div'); blank.className='empty-topics'; blank.textContent='Your research topics will appear here as you explore.'; topicList.append(blank);
  }
  const unsorted = convsByTopic.get(0) || [];
  if (unsorted.length) {
    const group = document.createElement('div'); group.className='topic-group unsorted-group';
    const header = document.createElement('div'); header.className='unsorted-label'; header.textContent='Unsorted'; group.append(header);
    const rows = document.createElement('div'); rows.className='conversation-items';
    for (const conv of unsorted) {
      const item=document.createElement('div');item.className='conversation-row';
      const button=document.createElement('button');button.className='conversation-item'+(conv.id===activeConversation?' selected':'');button.textContent=conv.title;button.title=conv.title;button.onclick=()=>loadConversation(conv.id);
      item.append(button,makeMenu(conv,[{label:'Rename / move',run:openConversationEditor},{label:'Delete conversation',danger:true,run:deleteConversation}]));rows.append(item);
    }
    group.append(rows); topicList.append(group);
  }
}

function setCurrentTitle(title) { $('#crumb').textContent = title || 'New research'; }
function expandTopicPath(topicId) {
  let topic = appState.topics.find(item => item.id === topicId);
  while (topic) {
    openTopics.add(topic.id);
    topic = topic.parent_id ? appState.topics.find(item => item.id === topic.parent_id) : null;
  }
}

let manageKind = null;
let managedRecord = null;
function openTopicEditor(topic) {
  if(!managementApiReady())return;
  manageKind='topic'; managedRecord=topic;
  $('#manageTitle').textContent='Edit topic'; $('#manageNameLabel').textContent='Topic name'; $('#manageName').value=topic.name;
  $('#manageGuidance').value=topic.agent_guidance||'';
  $('#manageTopicField').classList.add('hidden'); $('#manageGuidanceField').classList.remove('hidden');
  $('#manageStatus').textContent=''; $('#manageModal').classList.remove('hidden'); $('#manageName').focus();
}
function openConversationEditor(conversation) {
  if(!managementApiReady())return;
  manageKind='conversation'; managedRecord=conversation;
  $('#manageTitle').textContent='Edit conversation'; $('#manageNameLabel').textContent='Conversation name'; $('#manageName').value=conversation.title;
  $('#manageGuidanceField').classList.add('hidden'); $('#manageTopicField').classList.remove('hidden');
  const select=$('#manageTopic'); select.replaceChildren();
  const unsorted=document.createElement('option');unsorted.value='';unsorted.textContent='Unsorted';select.append(unsorted);
  const children=new Map(); for(const topic of appState.topics){const key=topic.parent_id||0;if(!children.has(key))children.set(key,[]);children.get(key).push(topic);}
  const addOptions=(list,depth=0)=>{for(const topic of list){const option=document.createElement('option');option.value=topic.id;option.textContent=`${'— '.repeat(depth)}${topic.name}`;select.append(option);addOptions(children.get(topic.id)||[],depth+1);}};
  addOptions(children.get(0)||[]); select.value=conversation.topic_id??'';
  $('#manageStatus').textContent=''; $('#manageModal').classList.remove('hidden'); $('#manageName').focus();
}
function closeManage() { $('#manageModal').classList.add('hidden'); manageKind=null; managedRecord=null; }
async function deleteConversation(conversation) {
  if(!managementApiReady())return;
  if(!window.confirm(`Delete “${conversation.title}” and its chat history? Saved source and document memory will be kept.`)) return;
  try {
    const data=await api('/api/conversations/delete',{id:conversation.id}); appState=data.state;
    if(activeConversation===conversation.id){activeConversation=null;messagesEl.replaceChildren();$('#welcome').classList.remove('hidden');setCurrentTitle('New research');}
    updateConnection();renderSidebar();
  } catch(e){showError(e.message);}
}
async function deleteTopic(topic) {
  if(!managementApiReady())return;
  const where=topic.parent_id?'its conversations will move to the parent topic':'its conversations will move to Unsorted';
  const nested=' Any nested topics will move up one level.';
  if(!window.confirm(`Delete the “${topic.name}” topic? ${where}.${nested} Saved source records will be kept.`)) return;
  try {
    const data=await api('/api/topics/delete',{id:topic.id});appState=data.state;
    if(activeConversation){const active=appState.conversations.find(c=>c.id===activeConversation);if(active?.topic_id)expandTopicPath(active.topic_id);}
    updateConnection();renderSidebar();
  } catch(e){showError(e.message);}
}
async function saveManagedRecord(event) {
  event.preventDefault();if(!managedRecord)return;
  if(!managementApiReady())return;
  const name=$('#manageName').value.trim();
  try {
    let data;
    if(manageKind==='topic') data=await api('/api/topics/update',{id:managedRecord.id,name,agent_guidance:$('#manageGuidance').value});
    else data=await api('/api/conversations/update',{id:managedRecord.id,title:name,topic_id:$('#manageTopic').value||null});
    appState=data.state;
    if(manageKind==='conversation'&&activeConversation===managedRecord.id){const active=appState.conversations.find(c=>c.id===activeConversation);if(active?.topic_id)expandTopicPath(active.topic_id);setCurrentTitle(active?.title||'New research');}
    closeManage();updateConnection();renderSidebar();
  } catch(e){$('#manageStatus').textContent=e.message;}
}
function scrollBottom() { requestAnimationFrame(() => { scroller.scrollTop = scroller.scrollHeight; }); }

function addUserMessage(text) {
  $('#welcome').classList.add('hidden');
  const row = document.createElement('div'); row.className = 'message user';
  row.innerHTML = `<div class="avatar">◌</div><div class="bubble"></div>`;
  row.querySelector('.bubble').textContent = text;
  messagesEl.append(row); scrollBottom();
}

function addAssistant(result) {
  $('#welcome').classList.add('hidden');
  const row = document.createElement('div'); row.className = 'message assistant';
  const avatar = document.createElement('div'); avatar.className = 'avatar'; avatar.textContent = '✳';
  const bubble = document.createElement('div'); bubble.className = 'bubble';
  const answer = document.createElement('div'); answer.className = 'answer-copy'; answer.textContent = result.answer || 'I could not form a concise answer from the sources found.';
  bubble.append(answer);
  if (result.sources?.length) {
    const heading = document.createElement('div'); heading.className = 'section-heading'; heading.textContent = `Sources · ${result.sources.length}`; bubble.append(heading);
    const list = document.createElement('div'); list.className = 'source-list';
    result.sources.forEach((source, index) => {
      const card = document.createElement('article'); card.className = 'source-card';
      const top = document.createElement('div'); top.className = 'source-top';
      const number = document.createElement('span'); number.className = 'source-number'; number.textContent = String(index+1).padStart(2,'0');
      const main = document.createElement('div'); main.className = 'source-main';
      const link = document.createElement('a'); link.className='source-title'; link.textContent=source.title || 'Open source';
      link.href = source.url; link.target='_blank'; link.rel='noopener noreferrer';
      const meta = document.createElement('div'); meta.className='source-meta'; meta.textContent = `${source.source_name || 'Web source'} · ${source.type || 'web'}`;
      main.append(link, meta); top.append(number,main); card.append(top);
      const summary = document.createElement('div'); summary.className='source-summary'; summary.textContent=source.summary || '';
      card.append(summary);
      if (source.relevance) { const rel=document.createElement('div');rel.className='source-relevance';rel.textContent=`Why it’s useful: ${source.relevance}`;card.append(rel); }
      if (source.bias) { const note=document.createElement('div');note.className='source-note';note.textContent=`Perspective note: ${source.bias}`;card.append(note); }
      if (source.access) { const note=document.createElement('div');note.className='source-note access';note.textContent=`Access note: ${source.access}`;card.append(note); }
      if (source.document_id && source.topic_id) {
        const feedback=document.createElement('div');feedback.className='feedback';
        const feedbackKey=`${source.document_id}:${source.topic_id}`;
        const savedFeedback=appState.feedback[feedbackKey];
        const label=document.createElement('span');
        const renderFeedbackState=()=>{
          const rating=appState.feedback[feedbackKey]?.last_rating;
          label.textContent=rating===1?'You marked this useful.':rating===-1?'You marked this not useful.':'Was this useful?';
          feedback.querySelectorAll('button').forEach(button=>{
            const selected=Number(button.dataset.rating)===rating;
            button.classList.toggle('chosen',selected);button.setAttribute('aria-pressed',String(selected));
          });
        };
        feedback.append(label);
        for (const [rating,text] of [[1,'Yes'],[-1,'No']]) {
          const btn=document.createElement('button');btn.textContent=text;btn.dataset.rating=String(rating);
          btn.onclick=async()=>{try{const data=await api('/api/feedback',{document_id:source.document_id,topic_id:source.topic_id,rating});appState.feedback[feedbackKey]=data.feedback;renderFeedbackState();renderSuggestions();}catch(e){showError(e.message)}};
          feedback.append(btn);
        }
        if(savedFeedback) renderFeedbackState();
        card.append(feedback);
      }
      list.append(card);
    });
    bubble.append(list);
  }
  if (result.key_disagreements) {
    const extra=document.createElement('div');extra.className='answer-extra';extra.innerHTML=`<strong>Different perspectives</strong><div>${esc(result.key_disagreements)}</div>`;bubble.append(extra);
  }
  if (result.follow_up_questions?.length) {
    const extra=document.createElement('div');extra.className='answer-extra';
    extra.innerHTML=`<strong>Questions to explore next</strong><ul>${result.follow_up_questions.map(q=>`<li>${esc(q)}</li>`).join('')}</ul>`;bubble.append(extra);
  }
  if (result.related_topics?.length) {
    const extra=document.createElement('div');extra.className='answer-extra';extra.textContent=`Also connected to: ${result.related_topics.join(' · ')}`;bubble.append(extra);
  }
  if (result.timing) {
    const duration = seconds => seconds < 0.1 ? `${Math.round(seconds * 1000)} ms` : `${seconds.toFixed(1)} s`;
    const note=document.createElement('div');note.className='assistant-timing';
    const timing=result.timing;
    const legacyTotal=Number(timing.setup || 0)+Number(timing.research || 0)+Number(timing.finish || 0);
    const total=Number.isFinite(Number(timing.total)) ? Number(timing.total) : legacyTotal;
    note.textContent=`Total time: ${duration(total)}`;
    bubble.append(note);
  }
  row.append(avatar,bubble); messagesEl.append(row); scrollBottom();
}

function addStoredMessage(message) {
  if (message.role === 'user') addUserMessage(message.content);
  else if (typeof message.content === 'object') addAssistant(message.content);
  else {
    const row=document.createElement('div');row.className='message assistant';row.innerHTML='<div class="avatar">✳</div><div class="bubble"></div>';row.querySelector('.bubble').textContent=message.content;messagesEl.append(row);
  }
}

async function refreshState(forceAgentRefresh=false) {
  appState = await api(forceAgentRefresh ? '/api/state?refresh=1' : '/api/state');
  if ($('#agentSelect')) $('#agentSelect').value = appState.agent_id || 'codex';
  updateConnection(); renderSidebar(); renderSuggestions();
}

async function loadConversation(id) {
  const requestedRevision = ++viewRevision;
  try {
    const data = await api(`/api/conversations/${encodeURIComponent(id)}`);
    if (requestedRevision !== viewRevision) return;
    activeConversation = id; messagesEl.replaceChildren(); $('#welcome').classList.add('hidden');
    setCurrentTitle(data.conversation.title);
    await refreshState();
    if (requestedRevision !== viewRevision || activeConversation !== id) return;
    data.messages.forEach(addStoredMessage);
    if (data.conversation.topic_id) expandTopicPath(data.conversation.topic_id);
    renderSidebar();
    if (window.innerWidth <= 760) $('#sidebar').classList.remove('open');
    scrollBottom();
  } catch(e) { showError(e.message); }
}

async function newConversation() {
  viewRevision++;
  nextSuggestionCycle();
  renderSuggestions();
  activeConversation=null; messagesEl.replaceChildren(); $('#welcome').classList.remove('hidden');
  setCurrentTitle('New research'); renderSidebar(); $('#question').focus();
}

async function sendQuestion(text) {
  if (sending || !text.trim()) return;
  if (!managementApiReady()) return;
  if (!appState.configured) { openSettings(); return; }
  const requestRevision = viewRevision;
  const requestConversation = activeConversation;
  sending=true; $('#sendButton').disabled=true; $('#question').value=''; autoSize();
  addUserMessage(text);
  $('#loadingCard').classList.remove('hidden'); scrollBottom();
  try {
    const data=await api('/api/chat',{conversation_id:requestConversation,message:text});
    $('#loadingCard').classList.add('hidden');
    appState=data.state; updateConnection(); renderSuggestions();
    const sameView = requestRevision === viewRevision && activeConversation === requestConversation;
    if (sameView) {
      activeConversation=data.conversation_id || requestConversation;
      addAssistant(data.result);
      const active=appState.conversations.find(c=>c.id===activeConversation);
      if(active?.topic_id) expandTopicPath(active.topic_id);
      renderSidebar();
      setCurrentTitle(appState.conversations.find(c=>c.id===activeConversation)?.title || data.result.title || 'Research');
    } else {
      renderSidebar();
      if (data.conversation_id && activeConversation === data.conversation_id) {
        await loadConversation(data.conversation_id);
      }
    }
  } catch(e) {
    $('#loadingCard').classList.add('hidden'); showError(e.message);
  } finally {
    sending=false; $('#sendButton').disabled=false;
    if (requestRevision === viewRevision) $('#question').focus();
  }
}

function autoSize() { const field=$('#question'); field.style.height='auto'; field.style.height=`${Math.min(field.scrollHeight,150)}px`; }
function openSettings() { $('#settingsModal').classList.remove('hidden'); $('#settingsStatus').textContent=appState.api_version < 4 ? outdatedServerMessage() : appState.setup_message || 'Checking selected agent…'; }
function closeSettings() { $('#settingsModal').classList.add('hidden'); }
function setTheme(theme) {
  const dark = theme === 'dark';
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  const toggle = $('#themeToggle');
  toggle.textContent = dark ? '☼' : '☾';
  toggle.setAttribute('aria-label', dark ? 'Switch to light mode' : 'Switch to dark mode');
  toggle.title = dark ? 'Switch to light mode' : 'Switch to dark mode';
  document.querySelector('meta[name="theme-color"]').content = dark ? '#171a18' : '#f8f8f6';
  try { localStorage.setItem('research-theme', dark ? 'dark' : 'light'); } catch (_) {}
}

$('#composer').addEventListener('submit', e=>{e.preventDefault();sendQuestion($('#question').value);});
$('#question').addEventListener('input',autoSize);
$('#question').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();$('#composer').requestSubmit();}});
$('#newChat').onclick=newConversation;
$('#openSettings').onclick=openSettings;$('#topSettings').onclick=openSettings;
$('#closeSettings').onclick=closeSettings;
$('#settingsModal').addEventListener('click',e=>{if(e.target===$('#settingsModal'))closeSettings();});
$('#closeManage').onclick=closeManage;$('#cancelManage').onclick=closeManage;
$('#manageModal').addEventListener('click',e=>{if(e.target===$('#manageModal'))closeManage();});
$('#manageForm').addEventListener('submit',saveManagedRecord);
$('#themeToggle').onclick=()=>setTheme(document.documentElement.dataset.theme==='dark'?'light':'dark');
$('#agentSelect').addEventListener('change', async()=>{
  if (!managementApiReady()) { $('#agentSelect').value=appState.agent_id || 'codex'; return; }
  $('#settingsStatus').textContent='Saving agent choice…';
  try { const data=await api('/api/settings/agent',{agent_id:$('#agentSelect').value}); appState=data.state; updateConnection(); $('#settingsStatus').textContent=appState.setup_message; }
  catch(e) { $('#settingsStatus').textContent=e.message; }
});
$('#checkSetup').onclick=async()=>{
  if (!managementApiReady()) { $('#settingsStatus').textContent=outdatedServerMessage(); return; }
  $('#settingsStatus').textContent='Checking selected agent…';
  try { await refreshState(true); $('#settingsStatus').textContent=appState.setup_message; if(appState.configured)setTimeout(closeSettings,900); }
  catch(e) { $('#settingsStatus').textContent=e.message; }
};
$('#sidebarToggle').onclick=()=>{
  if(window.innerWidth<=760) $('#sidebar').classList.remove('open');
  else document.querySelector('.app-shell').classList.toggle('sidebar-collapsed');
};
$('#sidebarReopen').onclick=()=>document.querySelector('.app-shell').classList.remove('sidebar-collapsed');
$('#mobileMenu').onclick=()=>document.querySelector('.sidebar').classList.toggle('open');
document.querySelectorAll('.suggestion').forEach(button=>button.onclick=()=>sendQuestion(button.dataset.prompt));

(async()=>{
  setTheme(document.documentElement.dataset.theme || 'dark');
  nextSuggestionCycle();
  try{await refreshState(); if(!appState.configured) openSettings();}
  catch(e){renderSuggestions();showError(`The local app could not load its memory: ${e.message}`);}
})();
