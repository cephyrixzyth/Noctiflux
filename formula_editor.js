function editFormulaFields(dialog, initial, isNew) {
    let doc = structuredClone(initial)
    const dataByType = new Map([[doc.MediaType, doc.Data]])
    const form = document.createElement('div')
    const advanced = document.createElement('textarea')
    advanced.rows = 16
    advanced.style.width = '100%'
    advanced.setAttribute('aria-label', 'Formula JSON')
    advanced.hidden = true
    const error = make('p', '')
    const switchMode = actionButton('Edit JSON', () => {
        try {
            if (advanced.hidden) {
                advanced.value = JSON.stringify(doc, null, 2)
            } else {
                const next = JSON.parse(advanced.value)
                if (!next || !['Audio', 'Video', 'Image'].includes(next.MediaType) ||
                    !next.Data || typeof next.Data !== 'object' || Array.isArray(next.Data)) {
                    throw Error('Choose a formula with a media type and settings.')
                }
                doc = next
                dataByType.set(doc.MediaType, doc.Data)
                draw()
            }
            advanced.hidden = !advanced.hidden
            form.hidden = !advanced.hidden
            switchMode.textContent = advanced.hidden ? 'Edit JSON' : 'Edit fields'
            error.textContent = ''
        } catch (e) { error.textContent = e.message }
    })
    const resolutions = ['Automatic','Sd','Hd720p','FullHd1080p','Qhd1440p','Uhd4k']
    const rates = [0,22050,32000,44100,48000,88200,96000,176400,192000]
    function field(host, obj, key, labelText, options = {}) {
        const label = make('label', labelText)
        const input = document.createElement(options.choices ? 'select' : 'input')
        input.setAttribute('aria-label', labelText)
        const value = obj[key] ?? options.fallback ?? ''
        if (options.choices) {
            const choices = [...options.choices]
            if (!choices.some(v => String(v) === String(value))) choices.push(value)
            for (const choice of choices) input.add(new Option(String(choice) || 'Automatic', String(choice)))
        } else {
            input.type = options.type || 'text'
            if (options.min !== undefined) input.min = options.min
            if (options.max !== undefined) input.max = options.max
            if (options.step !== undefined) input.step = options.step
        }
        if (input.type === 'checkbox') input.checked = Boolean(value)
        else input.value = Array.isArray(value) ? value.join(', ') : value
        input.oninput = () => {
            if (input.type === 'checkbox') obj[key] = input.checked
            else if (options.list) obj[key] = input.value.split(',').map(s => s.trim()).filter(Boolean)
            else if (options.number || input.type === 'number') obj[key] = input.value === '' ? null : Number(input.value)
            else obj[key] = input.value
        }
        if (options.changed) input.onchange = () => { input.oninput(); options.changed() }
        label.append(input)
        host.append(label)
        return input
    }
    const toggle = (host, obj, key, name, changed) => field(host,obj,key,name,{type:'checkbox',changed})
    const number = (host,obj,key,name,min,max,fallback) => field(host,obj,key,name,{type:'number',min,max,fallback})
    function section(host,title) {
        const group = document.createElement('fieldset')
        group.append(make('legend',title))
        host.append(group)
        return group
    }
    function profiles(host, settings, title, base, fields) {
        const rows = settings.Profiles || []
        rows.forEach((profile, index) => {
            const group = section(host,title+' '+(index+1))
            fields(group,profile)
            group.append(actionButton('Remove '+title.toLowerCase(), () => { rows.splice(index,1); draw() }))
        })
        host.append(actionButton('Add '+title.toLowerCase(), () => {
            settings.Profiles = [...rows, base()]
            draw()
        }))
    }
    function defaults(type) {
        if (type === 'Audio') return {Codec:'mp3',BitrateKbps:128,SampleRate:0,Normalization:'Off'}
        if (type === 'Image') return {Format:'PNG',Quality:85,ResizeMode:'Off',ResizeWidth:512,ResizeHeight:512}
        return {Container:'mkv',Video:{CopyVideo:false,Profiles:[newVideoProfile()]},
                Audio:{CopyAudio:true,Profiles:[]},Subtitle:{ProcessMode:'Copy',Types:3}}
    }
    function newVideoProfile() {
        return {Resolution:'Automatic',Codec:'hevc',ScaledResolution:'Automatic',EncodingMethod:'Optimized',
                OptimizeMode:'Balanced',OptimizeQuality:'Good',Quality:7,Speed:3,Bitrate:5000,FrameRate:0,
                UseMaxHourlySize:false,MaxHourlySizeMB:1000,LargerFileStrategy:'Accept'}
    }
    function drawVideo(data) {
        field(form,data,'Container','Container',{choices:['mkv','mp4','mov','webm','gif'],fallback:'mkv'})
        field(form,data,'LookupMethod','Metadata lookup',{choices:['None','Movie','TVShow'],fallback:'None'})
        toggle(form,data,'TrimSilence','Trim trailing silence')
        field(form,data,'DefaultLanguage','Default language')
        const video = data.Video || {}, audio = data.Audio || {}, subtitle = data.Subtitle || {}
        // Only materialize an absent section when one of its controls is edited.
        const sectionFor = (key,model,title) => {
            const group = section(form,title)
            const store = () => { data[key] = model }
            group.addEventListener('input',store,true)
            group.addEventListener('change',store,true)
            group.addEventListener('click',event => { if(event.target.closest('button')) store() },true)
            return group
        }
        const vg = sectionFor('Video',video,'Video')
        toggle(vg,video,'CopyVideo','Copy video streams',draw)
        if (!video.CopyVideo) profiles(vg,video,'Video profile',newVideoProfile,(group,p) => {
            field(group,p,'Resolution','Match source resolution',{choices:resolutions,fallback:'Automatic'})
            field(group,p,'Codec','Video codec',{choices:['av1','h264','hevc','vp9'],fallback:'hevc'})
            field(group,p,'Encoder','Encoder')
            field(group,p,'ScaledResolution','Output resolution',{choices:resolutions,fallback:'Automatic'})
            field(group,p,'EncodingMethod','Encoding method',{choices:['Bitrate','Quality','Optimized'],fallback:'Optimized',changed:draw})
            const method = p.EncodingMethod ?? 'Optimized'
            if (method === 'Bitrate') {
                field(group,p,'BitrateMode','Bitrate mode',{choices:['Fixed','TotalSize'],fallback:'Fixed',changed:draw})
                if (p.BitrateMode === 'TotalSize') number(group,p,'BitrateSizeMb','Target size (MB)',1,undefined,700)
                else number(group,p,'Bitrate','Video bitrate (kbps)',1,undefined,5000)
            } else if (method === 'Optimized') {
                field(group,p,'OptimizeMode','Optimization mode',{choices:['Balanced','FastScan','Thorough'],fallback:'Balanced'})
                field(group,p,'OptimizeQuality','Target quality',{choices:['Acceptable','Fair','Good','Excellent','Lossless'],fallback:'Good'})
                field(group,p,'LargerFileStrategy','Larger file handling',{choices:['Accept','TargetBitrate','RemuxVideo','KeepOriginal'],fallback:'Accept'})
                toggle(group,p,'UseMaxHourlySize','Limit size per hour',draw)
                if(p.UseMaxHourlySize) number(group,p,'MaxHourlySizeMB','Maximum MB per hour',1,undefined,1000)
            } else if (method === 'Quality') {
                number(group,p,'Quality','Encoding quality',1,9,7)
                number(group,p,'Speed','Encoding speed',1,5,3)
            }
            field(group,p,'FrameRate','Frame rate (0 = source)',{type:'number',step:'any',min:0,fallback:0})
            toggle(group,p,'CropBlackBars','Crop black bars')
        })
        const ag = sectionFor('Audio',audio,'Audio')
        toggle(ag,audio,'CopyAudio','Copy audio streams',draw)
        if (!audio.CopyAudio) profiles(ag,audio,'Audio profile',
            () => ({Id:crypto.randomUUID(),Languages:[],Codec:'aac',ChannelLayout:2,BitratePerChannel:96}),
            (group,p) => {
                field(group,p,'Languages','Source languages (comma-separated)',{list:true})
                field(group,p,'Codec','Audio codec',{choices:['copy','aac','ac3','eac3','mp3','flac','opus'],fallback:'aac'})
                field(group,p,'ChannelLayout','Channel layout',{choices:[0,1,2,5.1,7.1],number:true,fallback:2})
                number(group,p,'BitratePerChannel','Bitrate per channel (kbps)',0,undefined,96)
                field(group,p,'SampleRate','Sample rate (Hz)',{choices:rates,number:true,fallback:0})
                field(group,p,'NormalizationMode','Normalization',{choices:['Off','NightMode','Cinema','Standard'],fallback:'Off'})
                toggle(group,p,'AllowLowerChannels','Allow fewer channels')
                toggle(group,p,'IsFallback','Fallback profile')
            })
        toggle(ag,audio,'SetMissingLanguages','Set missing audio languages')
        field(ag,audio,'TitleFormat','Audio track title')
        field(ag,audio,'DefaultTrack','Default audio track')
        field(ag,audio,'DefaultTrackLanguage','Default audio language')
        const sg = sectionFor('Subtitle',subtitle,'Subtitles')
        field(sg,subtitle,'ProcessMode','Subtitle processing',{choices:['Copy','Process','Remove'],fallback:'Copy',changed:draw})
        if(subtitle.ProcessMode === 'Process') {
            field(sg,subtitle,'Languages','Subtitle languages (comma-separated)',{list:true})
            field(sg,subtitle,'DefaultTrack','Default subtitle track',{choices:['None','First','Forced'],fallback:'None'})
            field(sg,subtitle,'DefaultTrackLanguage','Default subtitle language')
            field(sg,subtitle,'TitleFormat','Subtitle track title')
            for(const [mask,title] of [[1,'Standard subtitles'],[2,'Forced subtitles'],[4,'SDH subtitles']]) {
                const label=make('label',title),box=document.createElement('input')
                box.type='checkbox';box.checked=Boolean((subtitle.Types??3)&mask)
                box.oninput=() => {const types=subtitle.Types??3;subtitle.Types=box.checked?types|mask:types&~mask}
                label.append(box);sg.append(label)
            }
            toggle(sg,subtitle,'ConvertImageSubtitles','Convert image subtitles')
            toggle(sg,subtitle,'StandardizeSubtitles','Standardize subtitles')
            toggle(sg,subtitle,'GenerateIfMissing','Generate missing subtitles')
        }

        const extras = data.Extras && typeof data.Extras === 'object' && !Array.isArray(data.Extras) ? data.Extras : {}
        const thumbnails = sectionFor('Extras', extras, 'Seek thumbnails')
        toggle(thumbnails, extras, 'EmbyBif', 'Emby BIF thumbnails')
        toggle(thumbnails, extras, 'JellyfinTrickplay', 'Jellyfin trickplay')
    }
    function draw() {
        form.replaceChildren()
        field(form,doc,'Name','Formula name')
        field(form,doc,'Description','Description')
        if (isNew) field(form,doc,'MediaType','Media type',{choices:['Audio','Image','Video'],changed:() => {
            if (!dataByType.has(doc.MediaType)) dataByType.set(doc.MediaType,defaults(doc.MediaType))
            doc.Data = dataByType.get(doc.MediaType)
            draw()
        }})
        const data = doc.Data
        if(doc.MediaType === 'Audio') {
            field(form,data,'Codec','Audio codec',{choices:['mp3','aac','opus','flac','wav','vorbis'],fallback:'mp3',changed:draw})
            if(!['flac','wav'].includes(data.Codec)) number(form,data,'BitrateKbps','Bitrate (kbps)',0,320,128)
            field(form,data,'SampleRate','Sample rate (Hz)',{choices:rates,number:true,fallback:0})
            field(form,data,'Normalization','Normalization',{choices:['Off','Music','Broadcast','Voice'],fallback:'Off'})
            toggle(form,data,'NormalizeTags','Normalize audio tags')
            field(form,data,'RenamePattern','Rename pattern',{changed:draw})
            if(data.RenamePattern==='Custom') field(form,data,'RenameCustomPattern','Custom rename pattern')
        } else if(doc.MediaType === 'Image') {
            field(form,data,'Format','Image format',{choices:['JPEG','PNG','WebP','Icon','Icns'],fallback:'PNG'})
            number(form,data,'Quality','Image quality',1,100,85)
            field(form,data,'ResizeMode','Resize mode',{choices:['Off','Contain','Cover','Fill','Pad'],fallback:'Off',changed:draw})
            if(data.ResizeMode && data.ResizeMode!=='Off') {
                number(form,data,'ResizeWidth','Width (px)',1,undefined,512)
                number(form,data,'ResizeHeight','Height (px)',1,undefined,512)
            }
        } else drawVideo(data)
    }
    draw()
    dialog.append(form,advanced,switchMode,error)
    return () => {
        if (!advanced.hidden) return JSON.parse(advanced.value)
        for(const input of form.querySelectorAll('input')) {
            if(!input.reportValidity()) throw Error(input.validationMessage)
        }
        return doc
    }
}
