# Getting useful Smart Search results

## Translate the request into a library query

Keep one source and one event together. Add material, perspective or texture only if the user needs it. Translate ordinary conversation into vocabulary used by sound librarians. Keep proper names and product identifiers intact.

| Request | First query | Optional follow-up |
|---|---|---|
| 用力关上金属门 | metal door slam | metal door close hard |
| 碎石路上的脚步 | footsteps on gravel | gravel footsteps boots |
| 玻璃瓶摔碎 | glass bottle smash | glass bottle break |
| 狗叫 | dog barking | dog bark |
| 远处的雷声 | distant thunder | distant thunder rumble |
| 直升机飞过 | helicopter flyby | helicopter fly by |
| 雨打铁皮屋顶 | rain on metal roof | rain metal roof |
| 拔剑出鞘 | sword unsheathe | sword draw |
| 汽车轮胎打滑 | car tire skid | car tire screech |
| 电脑键盘打字 | computer keyboard typing | keyboard typing |
| 科幻界面短提示音 | short sci-fi UI beep | sci-fi UI bleep short |
| 低沉电影冲击音 | deep cinematic impact | cinematic bass hit |

A short query like `UI` alone can skip smart expansion. Use `UI beep` or `UI click` if that is what the user requested. Mixed language is useful for a known exact term. There is no need to repeat every concept in two languages.

One Smart Search can already produce up to three CLAP prompts covering the overall event, its identity and acoustic characteristics. Adding many near-duplicates can displace useful results. If the first pass misses the target, check library scope, fallback warnings and overly restrictive filters before changing a key noun or verb. Keep distinct user requests in separate batch slots.

## Sound qualities and constraints

FnWave can use signal features when the query describes the sound. Each extra qualifier can shift ranking. Use only relevant ones.

| Quality | Examples |
|---|---|
| Short release or long tail | short, tight, dry / long, reverb, decay |
| Attack | sharp, punchy, impact / soft, smooth |
| Spectral balance | bright, airy, metallic / deep, bass, muffled |
| Texture or pitch | noisy, grainy, hiss / tonal, resonant, ring |
| Motion | whoosh, sweep, riser |

“Short” can favor a tight tail even when the file is long. Use a duration filter for a maximum file length. A high semantic score may surface an unexpected recording with a similar texture. Check literal identity if the user needs that specific source. Keep the agent responsible for any creative decisions.

## What was measured

In a Windows trial on 243,764 assets from five libraries, 12 requests per style were checked against names, descriptions, tags, categories and duration. A hit required at least one clear match in FnWave's first five results after refinement.

| Query style | Requests with a hit |
|---|---:|
| Short English phrase | 11/12 |
| Alternate short English phrase | 11/12 |
| Short Chinese phrase | 8/12 |
| Mixed Chinese and English | 7/12 |
| English sentence | 7/12 |
| Conversational Chinese sentence | 2/12 |

In 61 of 72 searches the first result changed after refinement. In a separate warm-cache comparison using the original client, a second Smart query yielded 111 clear matches across 180 slots versus 108 with a single Smart query plus ordinary search. Median elapsed time increased from 1.08 to 1.92 seconds. These are metadata checks on one collection, with no listening panel. They favor exact names. Use them as starting guidance, especially for English-labelled collections. Other libraries, models, preferences and hardware can differ.
