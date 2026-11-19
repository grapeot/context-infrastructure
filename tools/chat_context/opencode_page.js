function readConversation([sid, move]) {
  if (!location.pathname.endsWith('/c/' + sid)) return {waiting:true};
  const headings = [...document.querySelectorAll('h4[data-conversation-role]')];
  const bodies = headings.map(h => [h.dataset.conversationRole, h.nextElementSibling])
    .filter(([role, el]) => ['user','assistant'].includes(role) && el?.getBoundingClientRect().width);
  if (!bodies.length) return {waiting:true};
  let sc = bodies[0][1].parentElement;
  while (sc && !(sc.scrollHeight > sc.clientHeight + 4 && ['auto','scroll'].includes(getComputedStyle(sc).overflowY))) {
    sc = sc.parentElement;
  }
  sc = sc || document.scrollingElement;
  const gaps = new Set(), messages = [];
  for (const [role, el] of bodies) {
    const ids = el.closest('[data-chatgpt-search-message-ids]')?.dataset.chatgptSearchMessageIds;
    const text = el.innerText.trim();
    if (el.querySelector('img,video,audio,canvas,[download],[data-file-id],a[href*="/files/"]')) gaps.add('附件需核对');
    if (!text || !ids || text.startsWith('::chatgpt-content-reference')) {
      gaps.add('缺可核验正文或消息标识');
      continue;
    }
    messages.push({id:ids,role,text});
  }
  const result = {messages,source_url:location.href,top:sc.scrollTop < 3,
    bottom:Math.abs(sc.scrollHeight-sc.clientHeight-sc.scrollTop)<4,gaps:[...gaps]};
  const y = {top:0,down:sc.scrollTop + sc.clientHeight*0.8,bottom:sc.scrollHeight}[move];
  if (y !== undefined) sc.scrollTo({top:y,behavior:'instant'});
  return result;
}
