(() => {
  const emojiPattern = /(?:[0-9#*]\uFE0F?\u20E3|\p{Regional_Indicator}{2}|\p{Extended_Pictographic}(?:\uFE0F|\uFE0E)?(?:\p{Emoji_Modifier})?(?:\u200D\p{Extended_Pictographic}(?:\uFE0F)?(?:\p{Emoji_Modifier})?)*)/gu;
  const skippedParents = "script,style,textarea,input,select,option,code,pre,svg,[data-no-glass-emoji]";

  function isSkipped(textNode) {
    const parent = textNode.parentElement;
    return !parent || parent.closest(skippedParents + ",.emoji-glass");
  }

  function decorateText(textNode) {
    if (isSkipped(textNode)) return;
    const text = textNode.nodeValue;
    if (!text) return;

    emojiPattern.lastIndex = 0;
    const matches = Array.from(text.matchAll(emojiPattern));
    if (!matches.length) return;

    const fragment = document.createDocumentFragment();
    let cursor = 0;
    for (const match of matches) {
      if (match.index > cursor) {
        fragment.append(document.createTextNode(text.slice(cursor, match.index)));
      }
      const icon = document.createElement("span");
      icon.className = "emoji-glass";
      icon.textContent = match[0];
      fragment.append(icon);
      cursor = match.index + match[0].length;
    }
    if (cursor < text.length) {
      fragment.append(document.createTextNode(text.slice(cursor)));
    }
    textNode.replaceWith(fragment);
  }

  function decorateTree(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    while (walker.nextNode()) textNodes.push(walker.currentNode);
    textNodes.forEach(decorateText);
  }

  if (!document.body) return;
  decorateTree(document.body);

  new MutationObserver((records) => {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.nodeType === Node.TEXT_NODE) {
          decorateText(node);
        } else if (
          node.nodeType === Node.ELEMENT_NODE &&
          !node.closest(".emoji-glass")
        ) {
          decorateTree(node);
        }
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
})();
