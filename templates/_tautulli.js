    const mappings = $('#mappings'), addMap = $('#add-map'), resultTV = $('#tv-result');
    const addMapping = (pair = '') => {
      const row = document.createElement('div');
      row.className = 'mapping';
      const [plex, local] = pair.split('=');
      for (const [label, value] of [['Plex path', plex], ['potato path', local]]) {
        const input = document.createElement('input');
        input.type = 'text';
        input.placeholder = label;
        input.setAttribute('aria-label', label);
        input.value = value || '';
        input.disabled = addMap.disabled;
        if (label === 'potato path') input.setAttribute('list', 'folders-tv');
        row.append(input);
      }
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'btn';
      remove.textContent = 'Remove';
      remove.disabled = addMap.disabled;
      remove.onclick = () => row.remove();
      row.append(remove);
      mappings.append(row);
    };
    addMap.onclick = () => addMapping();
    $('#options-btn').addEventListener('click', () => {
      mappings.replaceChildren();
      resultTV.textContent = '';
      {{ tv.values_by_key.plex_paths | tojson }}.split(';').filter(Boolean).forEach(addMapping);
    });
    const optionFields = () => {
      const fields = {};
      optForm.querySelectorAll('input:enabled[name], select:enabled[name]').forEach((i) => {
        fields[i.name] = i.type === 'checkbox' ? (i.checked ? '1' : '0') : i.value;
      });
      if (!addMap.disabled) fields.plex_paths = [...mappings.children].map(row =>
        [...row.querySelectorAll('input')].map(i => i.value.trim()).join('=')).filter(pair => pair !== '=').join(';');
      return fields;
    };
    $('#test-tv').onclick = async () => {
      $('#test-tv').disabled = true;
      resultTV.textContent = 'Checking libraries… This can take up to a minute.';
      const r = await post({{ url_for('test_connection') | tojson }}, optionFields()).catch(() => null);
      $('#test-tv').disabled = false;
      resultTV.textContent = r?.message || r?.error || 'Couldn’t check the connection.';
    };
