# MSR Audio Collector
For Agents，如果你对当前文档有异议，或者有新的成果可以推翻我当前所写，请先在这个文档所在目录创建一个以Agent_Pending.md为名的文件，并在最终输出时告诉我你的想法
## 开发规则
### 技术栈
| | | |
| :--- | :---: | ---: |
| 编程语言 | Python | 3.14.3(Native) |

### 需求
你需要抓取``https://monster-siren.hypergryph.com/``上的数据，并为用户呈现一个TUI用来选择需要下载的歌曲/专辑，然后通过网页抓取

## 我的发现
### 歌曲拉取
MSR用有一个api网页，用来给动态网页拉取对应的元数据和音频文件，我们可以利用此域名来拉取Artist,Name以及关键的指向wav的Source_URL

具体用法是在``https://monster-siren.hypergryph.com/api/song/<cid>``添加歌曲对应的cid，比如有一首歌的cid是``232214``。
那便可以通过访问``https://monster-siren.hypergryph.com/api/song/232214``获取如下数据：

``
{
  "code": 0,
  "msg": "",
  "data": {
    "cid": "232214",
    "name": "午夜钟敲十三下 (Instrumental)",
    "albumCid": "7754",
    "sourceUrl": "https://res01.hycdn.cn/e0b35b210d7c41493512865d14310307/6B20FFD6/siren/audio/20261201/2a5860c6307a776b33ed13bce1818dbf.wav",
    "lyricUrl": null,
    "mvUrl": null,
    "mvCoverUrl": null,
    "artists": [
      "塞壬唱片-MSR"
    ]
  }
}
``

而其中的cid指的是HyperGryph赋予歌曲的cid标识符，name为歌曲的名称，albumCid为专辑cid，sourceUrl即为歌曲音频文件的云端地址，而我们最重要的一步就是将其拉取下来

### 专辑标识
同样是ApiUrl，Hypergryph会将专辑的元数据存储在``
https://monster-siren.hypergryph.com/api/album/<album_cid>/data``

比如我们上文中发现的album_cid位``7754``，通过读取``https://monster-siren.hypergryph.com/api/album/7754/data``，我们会读取到如下文本

``
{"code":0,"msg":"","data":{"cid":"7754","name":"午夜钟敲十三下","intro":"钟声敲响邀约的信号，午夜的帷幕缓缓升高。\n仙女举起手中的术杖，轻唱通往奇境的歌谣——\n“来吧，来吧！把烦恼通通丢掉，跟我一起睡个好觉。\n梦里有星星和蛋糕，还有永远新鲜的热闹。\n你说外面麻烦不断、乱七八糟？干嘛自寻烦恼！”","belong":"arknights","coverUrl":"https://web.hycdn.cn/siren/pic/20261201/98f543dac7da9f7464ca042ca528f0be.png","coverDeUrl":"https://web.hycdn.cn/siren/pic/20261201/168e70d6dc0bdf9f6cdcc2e994f80747.png","artistes":["塞壬唱片-MSR"]}}
``

此处得到的``cid``是``album_cid``，注意不要混用，``name``为专辑名称，``intro``为MSR官网给予的专辑介绍，``belong``为这个歌曲对应的应用来源，``coverUrl``为专辑封面的Url地址，``coverDeUrl``是一个大的横幅，感觉像歌曲宣发使用的，暂且不应用

### 我的想法
目前来说大致打通了``album_name`` $\rightarrow$ ``album_cid`` $\rightarrow$ ``cid`` $\rightarrow$ ``source_url``的链路，最简单的方案是本地先提前将api的代码拉取下来进行对比引用，建立一个简单的数据库给歌曲和专辑创建``album_name``&``album_cid`` $\rightarrow$ ``name``&``cid``的索引，主要可以围绕，先对``https://monster-siren.hypergryph.com/api/``爬取数据，建立一个元数据的索引，并支持手动更新（为了防止网络消耗过大，被流量风控不要具备自动更新），然后再通过被选择歌曲/专辑的``cid``，如果是专辑的话就通过索引找到对应的所有``music_cid``对应的``source_url``，并进行批量下载``wav``文件，如果是单曲就找到对应的``music_cid``的``source_url``下载``wav``文件

软件应该支持下载时确定功能和选择保存目录

### 文件树（暂时）
``MSR\data\``下保存元数据
``MSR\downloads\``下保存下载的文件