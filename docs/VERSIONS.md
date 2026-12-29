# MediaFlow 主仓历史源码索引

适用主仓 [hailanbb/mediaflow](https://github.com/hailanbb/mediaflow) · 2026-12-29 更新 · [恢复手册](RECOVERY.md) · [更新内容](VERSIONING.md)

**先找版本，再确认源码布局，最后选择相同版本的个人数据快照。** 下表的历史版本号按提交中的 `app/config.py` 核对。根目录版直接在仓库根目录运行。旧版双目录应先进入 `mediaflow-win` 或 `mediaflow-docker`。表格记录文件与提交对应关系，未逐版构建历史镜像或验证所有外部服务兼容性。

- “标签”可用 `git clone --branch v2.6.30 https://github.com/hailanbb/mediaflow.git MediaFlow-2.6.30` 取回。要取其他版本，替换版本号和目标目录。
- “提交”表示未找到对应的主仓标签。先完整克隆到新目录，再用下表的提交号执行 `git switch --detach 提交号`。相同源码版本有多次提交时，优先取远端标签，否则取主分支上标记该版本的最后一份源码。点击提交号可以查看完整哈希。
- **历史例外**　主仓某些早期标签保留了两套目录。部分旧本地克隆的 `v2.5.83` 标签可能与 GitHub 不同，建议新克隆并核对表中提交。没有确认独立的 `v2.6.6` 主仓快照，不能用同名更新记录代替可恢复提交。没有列出的版本请先在历史提交中核实源码，勿靠版本号猜测地址。
- v2.6.28 至 v2.6.30 有附注标签。v2.6.29 指向含对应文档的 `9ce150b`。当前说明在 `master/docs/`，旧标签下的说明可能仍在根目录。仅整理文档时保留原应用标签。

| 版本 | 取回依据 | 主仓定位 | 源码位置 | Docker 文件 |
|---|---|---|---|---|
| v2.6.47 | 标签 | [v2.6.47](https://github.com/hailanbb/mediaflow/tree/v2.6.47) | 根目录 | 有 |
| v2.6.46 | 标签 | [v2.6.46](https://github.com/hailanbb/mediaflow/tree/v2.6.46) | 根目录 | 有 |
| v2.6.45 | 标签 | [v2.6.45](https://github.com/hailanbb/mediaflow/tree/v2.6.45) | 根目录 | 有 |
| v2.6.44 | 标签 | [v2.6.44](https://github.com/hailanbb/mediaflow/tree/v2.6.44) | 根目录 | 有 |
| v2.6.43 | 标签 | [v2.6.43](https://github.com/hailanbb/mediaflow/tree/v2.6.43) | 根目录 | 有 |
| v2.6.42 | 标签 | [v2.6.42](https://github.com/hailanbb/mediaflow/tree/v2.6.42) | 根目录 | 有 |
| v2.6.41 | 标签 | [v2.6.41](https://github.com/hailanbb/mediaflow/tree/v2.6.41) | 根目录 | 有 |
| v2.6.40 | 标签 | [v2.6.40](https://github.com/hailanbb/mediaflow/tree/v2.6.40) | 根目录 | 有 |
| v2.6.39 | 标签 | [v2.6.39](https://github.com/hailanbb/mediaflow/tree/v2.6.39) | 根目录 | 有 |
| v2.6.38 | 标签 | [v2.6.38](https://github.com/hailanbb/mediaflow/tree/v2.6.38) | 根目录 | 有 |
| v2.6.37 | 标签 | [v2.6.37](https://github.com/hailanbb/mediaflow/tree/v2.6.37) | 根目录 | 有 |
| v2.6.36 | 标签 | [v2.6.36](https://github.com/hailanbb/mediaflow/tree/v2.6.36) | 根目录 | 有 |
| v2.6.35 | 标签 | [v2.6.35](https://github.com/hailanbb/mediaflow/tree/v2.6.35) | 根目录 | 有 |
| v2.6.34 | 标签 | [v2.6.34](https://github.com/hailanbb/mediaflow/tree/v2.6.34) | 根目录 | 有 |
| v2.6.33 | 标签 | [v2.6.33](https://github.com/hailanbb/mediaflow/tree/v2.6.33) | 根目录 | 有 |
| v2.6.32 | 标签 | [v2.6.32](https://github.com/hailanbb/mediaflow/tree/v2.6.32) | 根目录 | 有 |
| v2.6.31 | 标签 | [`77cd6f89a2b5`](https://github.com/hailanbb/mediaflow/commit/77cd6f89a2b5a3c1fbd182532b6d861873ebe2fa) | 根目录 | 有 |
| v2.6.30 | 标签 | [`057ca1be19b4`](https://github.com/hailanbb/mediaflow/commit/057ca1be19b46347f985cd1c088dcda56e384aaf) | 根目录 | 有 |
| v2.6.29 | 标签 | [`9ce150b4e9d4`](https://github.com/hailanbb/mediaflow/commit/9ce150b4e9d4d1ee471670871cf9645bfbf481db) | 根目录 | 有 |
| v2.6.28 | 标签 | [`5eebd5de3572`](https://github.com/hailanbb/mediaflow/commit/5eebd5de3572bcc14ca755b6da300cdc5dec0cb6) | 根目录 | 有 |
| v2.6.27 | 标签 | [`3b44996c4ddf`](https://github.com/hailanbb/mediaflow/commit/3b44996c4ddfab78a217a55fd26a3de4698a2266) | 根目录 | 有 |
| v2.6.26 | 提交 | [`e1bd925f432b`](https://github.com/hailanbb/mediaflow/commit/e1bd925f432be6e3d75672213f6e09f9f29da3d8) | 根目录 | 有 |
| v2.6.25 | 标签 | [`ffae85e4e990`](https://github.com/hailanbb/mediaflow/commit/ffae85e4e990a8539d07411646e6612ecfe0b11e) | 根目录 | 有 |
| v2.6.24 | 提交 | [`3e9375b1b683`](https://github.com/hailanbb/mediaflow/commit/3e9375b1b683bc57b648b9ce767c730c19197c7e) | 根目录 | 有 |
| v2.6.23 | 提交 | [`957afa7583cc`](https://github.com/hailanbb/mediaflow/commit/957afa7583cc7c57cf734b31dba8be5995ac7261) | 根目录 | 有 |
| v2.6.22 | 提交 | [`270cfd7e433d`](https://github.com/hailanbb/mediaflow/commit/270cfd7e433d800a101f51a552a0415bf39066f3) | 根目录 | 有 |
| v2.6.21 | 提交 | [`10fe2e48175a`](https://github.com/hailanbb/mediaflow/commit/10fe2e48175ae217a62fae2893e69a97050feb32) | 根目录 | 有 |
| v2.6.20 | 提交 | [`ab1447d3990d`](https://github.com/hailanbb/mediaflow/commit/ab1447d3990d433c790dc3f520a551c48c68f893) | 根目录 | 有 |
| v2.6.19 | 提交 | [`946993086f2c`](https://github.com/hailanbb/mediaflow/commit/946993086f2c0f0ee56fabf81b40993c20780128) | 根目录 | 有 |
| v2.6.18 | 提交 | [`9395c56a42b0`](https://github.com/hailanbb/mediaflow/commit/9395c56a42b08c4de014be3fc192b029bc7c1840) | 根目录 | 有 |
| v2.6.17 | 提交 | [`4b2af6dc3545`](https://github.com/hailanbb/mediaflow/commit/4b2af6dc354581eb2377e061fa9c84677690ee14) | 根目录 | 有 |
| v2.6.16 | 提交 | [`4e5ce3c27743`](https://github.com/hailanbb/mediaflow/commit/4e5ce3c277431a0fed314997c08174f098b94b14) | 根目录 | 有 |
| v2.6.15 | 提交 | [`1b0818af3a22`](https://github.com/hailanbb/mediaflow/commit/1b0818af3a227e50d8f6fe51f4ec6b40109c7752) | 根目录 | 有 |
| v2.6.14 | 提交 | [`1bd8a19c3f1d`](https://github.com/hailanbb/mediaflow/commit/1bd8a19c3f1de63dc15caf6f1f4d699b5fe68bd1) | 根目录 | 有 |
| v2.6.13 | 提交 | [`758447b107fb`](https://github.com/hailanbb/mediaflow/commit/758447b107fbb8a3dc83ae44c13ae9420816fe7e) | 根目录 | 有 |
| v2.6.12 | 标签 | [`048ddaf828bb`](https://github.com/hailanbb/mediaflow/commit/048ddaf828bb08d2a6f9e701e79211bd455703e2) | 根目录 | 有 |
| v2.6.11 | 标签 | [`c21c59771b30`](https://github.com/hailanbb/mediaflow/commit/c21c59771b30197cd2a777f23438d5bf11f54969) | 根目录 | 有 |
| v2.6.10 | 标签 | [`34c0e95bc0fe`](https://github.com/hailanbb/mediaflow/commit/34c0e95bc0fe4cf8d3bc4c99c573e1ac90a84f86) | 根目录 | 有 |
| v2.6.9 | 标签 | [`a32addcd5467`](https://github.com/hailanbb/mediaflow/commit/a32addcd54675fd175ef33a6168a55f64da7ba04) | 根目录 | 有 |
| v2.6.8 | 标签 | [`8bfca40f4140`](https://github.com/hailanbb/mediaflow/commit/8bfca40f4140b7af7426afe3177b180ea5944c49) | 根目录 | 有 |
| v2.6.7 | 标签 | [`ace0e911a46b`](https://github.com/hailanbb/mediaflow/commit/ace0e911a46b7d40358d24526110ed801aad6e45) | 根目录 | 有 |
| v2.6.5 | 提交 | [`6932781b3a78`](https://github.com/hailanbb/mediaflow/commit/6932781b3a78db26dd061ab930b96710cc46434b) | 根目录 | 有 |
| v2.6.4 | 提交 | [`12a312e6ed0b`](https://github.com/hailanbb/mediaflow/commit/12a312e6ed0be1eb5ed8b945da5ba6b49d110466) | 根目录 | 有 |
| v2.6.3 | 提交 | [`aeb8df2644b8`](https://github.com/hailanbb/mediaflow/commit/aeb8df2644b82a41bd4b66efa2d65acde1044633) | 根目录 | 有 |
| v2.6.2 | 标签 | [`9ef6e6adc095`](https://github.com/hailanbb/mediaflow/commit/9ef6e6adc095b4b109d9e12b91510c178cc2dba1) | 根目录 | 有 |
| v2.6.1 | 标签 | [`733ebfd580e4`](https://github.com/hailanbb/mediaflow/commit/733ebfd580e483519dc638c3cb4374ae0b14de96) | 根目录 | 有 |
| v2.6.0 | 标签 | [`d3ff31d5569d`](https://github.com/hailanbb/mediaflow/commit/d3ff31d5569df38f52ba03877bdac03163bb14bf) | 根目录 | 有 |
| v2.5.99 | 提交 | [`605f5f6de2bf`](https://github.com/hailanbb/mediaflow/commit/605f5f6de2bf0beea09fe80da401e9f947474512) | 根目录 | 有 |
| v2.5.98 | 标签 | [`5d940c66f2ca`](https://github.com/hailanbb/mediaflow/commit/5d940c66f2cafa639ff979e7220317653f3bf3fc) | 根目录 | 有 |
| v2.5.97 | 提交 | [`1ad72d26bb3b`](https://github.com/hailanbb/mediaflow/commit/1ad72d26bb3b38e1c23d396fc25ca7797ddc46e3) | 根目录 | 有 |
| v2.5.95 | 标签 | [`7fdec75b64b8`](https://github.com/hailanbb/mediaflow/commit/7fdec75b64b8e0b3b3e1b23b7fb97bc27dff330a) | 根目录 | 有 |
| v2.5.94 | 提交 | [`daec47eac450`](https://github.com/hailanbb/mediaflow/commit/daec47eac45002cad1bd82e48bdbe7a30b8eb564) | 根目录 | 有 |
| v2.5.93 | 提交 | [`0edcaf919ab1`](https://github.com/hailanbb/mediaflow/commit/0edcaf919ab1432196a232b1c8e550938ada8fc1) | 根目录 | 有 |
| v2.5.92 | 标签 | [`59ba7aaa8711`](https://github.com/hailanbb/mediaflow/commit/59ba7aaa871168fbb990f362cd805c7271639f5d) | 根目录 | 有 |
| v2.5.90 | 提交 | [`8e51cca852c5`](https://github.com/hailanbb/mediaflow/commit/8e51cca852c59fc1089cb98f44b66af340971c70) | 根目录 | 有 |
| v2.5.89 | 提交 | [`3280c0b006eb`](https://github.com/hailanbb/mediaflow/commit/3280c0b006ebbd182519d61dd455cd1656628352) | 根目录 | 有 |
| v2.5.88 | 标签 | [`0f798b93509d`](https://github.com/hailanbb/mediaflow/commit/0f798b93509dbc44147235eca2f0fc4a71f9a37e) | 根目录 | 有 |
| v2.5.87 | 提交 | [`3c456ec865da`](https://github.com/hailanbb/mediaflow/commit/3c456ec865da3ebc8f8d31e6e312d30249b23f79) | 根目录 | 有 |
| v2.5.86 | 提交 | [`92be18f9b800`](https://github.com/hailanbb/mediaflow/commit/92be18f9b8000b7ba9ebf7439531376ad2ab443e) | 根目录 | 有 |
| v2.5.85 | 提交 | [`27ba8838e09d`](https://github.com/hailanbb/mediaflow/commit/27ba8838e09d2ad75cb40865dbd838100d2dcee9) | 根目录 | 有 |
| v2.5.84 | 提交 | [`cb88d01a2ad2`](https://github.com/hailanbb/mediaflow/commit/cb88d01a2ad25e8755496abf51405969439c347a) | 根目录 | 有 |
| v2.5.83 | 标签 | [`d54a908cdbdb`](https://github.com/hailanbb/mediaflow/commit/d54a908cdbdb41e2c9cfdbe2b6261648b288168d) | 根目录 | 有 |
| v2.5.82 | 标签 | [`66d1eadaafe3`](https://github.com/hailanbb/mediaflow/commit/66d1eadaafe3d806f904ea8786ba54c01098268e) | 根目录 | 有 |
| v2.5.81 | 标签 | [`f35cc385ab0a`](https://github.com/hailanbb/mediaflow/commit/f35cc385ab0ac973ac41ed81d38829c3af8454e7) | 根目录 | 有 |
| v2.5.80 | 标签 | [`ea09bca629ad`](https://github.com/hailanbb/mediaflow/commit/ea09bca629ad7bf81fdaa83fac880e27c3f88eb6) | 根目录 | 有 |
| v2.5.79 | 标签 | [`8e6339891c5e`](https://github.com/hailanbb/mediaflow/commit/8e6339891c5ebcb3cf8bc9499883bc1d1bba8fa9) | 根目录 | 有 |
| v2.5.78 | 标签 | [`8ba36fdf6ca6`](https://github.com/hailanbb/mediaflow/commit/8ba36fdf6ca6516fead0113a68beb4077d57ffd1) | 根目录 | 有 |
| v2.5.77 | 标签 | [`55ab8b72e665`](https://github.com/hailanbb/mediaflow/commit/55ab8b72e665917722294f7dff93a91a53caa5f3) | 根目录 | 有 |
| v2.5.76 | 标签 | [`d0cf24e86efc`](https://github.com/hailanbb/mediaflow/commit/d0cf24e86efcc77b50c10fe7281debf90b79a107) | 根目录 | 有 |
| v2.5.75 | 标签 | [`ad345cc93ee3`](https://github.com/hailanbb/mediaflow/commit/ad345cc93ee39af11c1fc000d99840d428419ddc) | 根目录 | 有 |
| v2.5.74 | 标签 | [`61f968247b5f`](https://github.com/hailanbb/mediaflow/commit/61f968247b5f6f4176d78b1f6a323698fcaed0b5) | 根目录 | 有 |
| v2.5.73 | 标签 | [`ac28e48b96db`](https://github.com/hailanbb/mediaflow/commit/ac28e48b96dba65653c6f0b103b150f9a277e47a) | 根目录 | 有 |
| v2.5.72 | 标签 | [`795e0ae7d383`](https://github.com/hailanbb/mediaflow/commit/795e0ae7d383a8d78b23c0baf0433a59bf6f3b2f) | 根目录 | 有 |
| v2.5.71 | 标签 | [`cfca55812aaa`](https://github.com/hailanbb/mediaflow/commit/cfca55812aaab070dc1467a60a1f958f57801546) | 根目录 | 有 |
| v2.5.69 | 标签 | [`4b17911c3eb6`](https://github.com/hailanbb/mediaflow/commit/4b17911c3eb67b58529aa6d1e17197a98d6600ae) | 根目录 | 有 |
| v2.5.68 | 提交 | [`0bec6be6b1d7`](https://github.com/hailanbb/mediaflow/commit/0bec6be6b1d711bd64cddb85228bcc41a0788b06) | 根目录 | 有 |
| v2.5.66 | 提交 | [`fbae4f7d5416`](https://github.com/hailanbb/mediaflow/commit/fbae4f7d54169dfac9fca004cda21a1f43879ba0) | 根目录 | 有 |
| v2.5.56 | 提交 | [`32e9e0a6d361`](https://github.com/hailanbb/mediaflow/commit/32e9e0a6d361bb09371e9164259637940497d7a2) | 根目录 | 有 |
| v2.5.53 | 标签 | [`ee7ec434f2ca`](https://github.com/hailanbb/mediaflow/commit/ee7ec434f2ca495a56f96679a76cd3baf8913879) | 根目录 | 有 |
| v2.5.50 | 提交 | [`5ac10a5ace53`](https://github.com/hailanbb/mediaflow/commit/5ac10a5ace531a47360884fe6af03edf2f1b8b2a) | 根目录 | 有 |
| v2.5.48 | 提交 | [`9382745cb9d3`](https://github.com/hailanbb/mediaflow/commit/9382745cb9d3d7c86d122711848b69829de5fde8) | 根目录 | 有 |
| v2.5.47 | 提交 | [`e66f3382cce8`](https://github.com/hailanbb/mediaflow/commit/e66f3382cce80133c4531f34375ff0d72ef51a25) | 根目录 | 有 |
| v2.5.46 | 提交 | [`28593e5899b6`](https://github.com/hailanbb/mediaflow/commit/28593e5899b68f39cb865bf08a054b2046fefb39) | 根目录 | 有 |
| v2.5.45 | 提交 | [`24f3199ad70f`](https://github.com/hailanbb/mediaflow/commit/24f3199ad70f19b05146903d4a4da0c3c978322d) | 根目录 | 有 |
| v2.5.44 | 提交 | [`af0c0458afd0`](https://github.com/hailanbb/mediaflow/commit/af0c0458afd07d2f6d914321f39243bb6bfec754) | 根目录 | 有 |
| v2.5.43 | 提交 | [`a0ebd13e561c`](https://github.com/hailanbb/mediaflow/commit/a0ebd13e561c075f57f75de92a0b75444ba08f94) | 根目录 | 有 |
| v2.5.42 | 提交 | [`5cf89ec65dba`](https://github.com/hailanbb/mediaflow/commit/5cf89ec65dbaefcee5d174e0a8cba6bb57bf4750) | 根目录 | 有 |
| v2.5.41 | 提交 | [`291412a6c6e6`](https://github.com/hailanbb/mediaflow/commit/291412a6c6e6ca7852796a8ceb3a1f68d2344b95) | 根目录 | 有 |
| v2.5.40 | 标签 | [`6bb34cc65ab0`](https://github.com/hailanbb/mediaflow/commit/6bb34cc65ab0e9cc5d60e6dc7300e362175d9ae5) | 根目录 | 有 |
| v2.5.39 | 标签 | [`d77c611b2f10`](https://github.com/hailanbb/mediaflow/commit/d77c611b2f10d86c740cfb0bfc30441a89128417) | 根目录 | 有 |
| v2.5.38 | 标签 | [`6c3858b00ccd`](https://github.com/hailanbb/mediaflow/commit/6c3858b00ccd4f7abd6b16b9ba8acad99ac8ded7) | 根目录 | 有 |
| v2.5.36 | 标签 | [`a0c64c638d9a`](https://github.com/hailanbb/mediaflow/commit/a0c64c638d9a490f0303a06bb69825a668b82419) | 根目录 | 有 |
| v2.5.35 | 标签 | [`98fbfc4c12df`](https://github.com/hailanbb/mediaflow/commit/98fbfc4c12dfdea634daf3cbf425115825f1c52c) | 根目录 | 有 |
| v2.5.34 | 提交 | [`5fba3c36b202`](https://github.com/hailanbb/mediaflow/commit/5fba3c36b202eb77c56b1e69fe323ead8cdb8449) | 根目录 | 有 |
| v2.5.33 | 提交 | [`2fc68c94fa48`](https://github.com/hailanbb/mediaflow/commit/2fc68c94fa4849241258f903b441c58b67cfd095) | 根目录 | 有 |
| v2.5.32 | 提交 | [`b66875dc39db`](https://github.com/hailanbb/mediaflow/commit/b66875dc39dbbb39f92ec4c30efd62ed837c9cab) | 根目录 | 有 |
| v2.5.31 | 标签 | [`8a1b9d94bf1a`](https://github.com/hailanbb/mediaflow/commit/8a1b9d94bf1af007c0735b954c5cb23041d0ed41) | 根目录 | 有 |
| v2.5.30 | 标签 | [`e9ad536a199f`](https://github.com/hailanbb/mediaflow/commit/e9ad536a199f66038bceeceb4b6913ebaa3acc1c) | 根目录 | 有 |
| v2.5.29 | 标签 | [`71d2ba7b0384`](https://github.com/hailanbb/mediaflow/commit/71d2ba7b038441112be036f14406a83dc055c7a1) | 根目录 | 有 |
| v2.5.28 | 标签 | [`943bedb5e561`](https://github.com/hailanbb/mediaflow/commit/943bedb5e5619239835fa93b2600c3509bc092ae) | 旧版双目录 | 见子目录 |
| v2.5.27 | 标签 | [`7662d5761cb5`](https://github.com/hailanbb/mediaflow/commit/7662d5761cb5824fe0380fc4f79be76a03c397a1) | 旧版双目录 | 见子目录 |
| v2.5.26 | 标签 | [`3de0979b11c5`](https://github.com/hailanbb/mediaflow/commit/3de0979b11c5c99bd73f14db6ac83ef32b75f151) | 旧版双目录 | 见子目录 |
| v2.5.25 | 标签 | [`ec951959d0d8`](https://github.com/hailanbb/mediaflow/commit/ec951959d0d83cf741ab88e5feb4e0150ad163ed) | 根目录 | 有 |
| v2.5.24 | 标签 | [`4ec521302a1b`](https://github.com/hailanbb/mediaflow/commit/4ec521302a1b70bc6df61b64045355bed9e82056) | 旧版双目录 | 见子目录 |
| v2.5.23 | 标签 | [`1045d06e8d47`](https://github.com/hailanbb/mediaflow/commit/1045d06e8d474576d7a59c0aaeeef072e921b331) | 旧版双目录 | 见子目录 |
| v2.5.22 | 标签 | [`313082c70310`](https://github.com/hailanbb/mediaflow/commit/313082c7031073408488f7fee58d9b7f7d18ae97) | 旧版双目录 | 见子目录 |
| v2.5.21 | 标签 | [`364607ee2a8d`](https://github.com/hailanbb/mediaflow/commit/364607ee2a8d06982dce8e6b71338ae544e69eac) | 根目录 | 有 |
| v2.5.20 | 标签 | [`2f54a6af4ae9`](https://github.com/hailanbb/mediaflow/commit/2f54a6af4ae984b71c1d59fa1bf21f6753115c83) | 根目录 | 有 |
| v2.5.19 | 标签 | [`d155ebcfad9b`](https://github.com/hailanbb/mediaflow/commit/d155ebcfad9b82c5da01b432c03d47c2dcca3d5e) | 根目录 | 有 |
| v2.5.18 | 标签 | [`2689330d83cc`](https://github.com/hailanbb/mediaflow/commit/2689330d83cc6559ad40ab3cf3ffd24f22949bc4) | 根目录 | 有 |
| v2.5.17 | 标签 | [`1dabbd2d726b`](https://github.com/hailanbb/mediaflow/commit/1dabbd2d726b0c938bd9159f4bb731e6a8bf641a) | 根目录 | 有 |
| v2.5.16 | 标签 | [`044370674ee8`](https://github.com/hailanbb/mediaflow/commit/044370674ee83ea5ec8bf1f54e34f8cc3c35c76a) | 根目录 | 有 |
| v2.5.15 | 标签 | [`be0385dc0452`](https://github.com/hailanbb/mediaflow/commit/be0385dc045249893d51cff447c34f669d08a593) | 根目录 | 有 |
| v2.5.14 | 标签 | [`aa9b25c10434`](https://github.com/hailanbb/mediaflow/commit/aa9b25c1043473e785dad04e8796f4fba33f26cb) | 旧版双目录 | 见子目录 |
| v2.5.13 | 标签 | [`fe4c4ed45ba2`](https://github.com/hailanbb/mediaflow/commit/fe4c4ed45ba277770d3c9ce4fcf7123b4fa355e3) | 根目录 | 有 |
| v2.5.12 | 标签 | [`5b16bd0b7008`](https://github.com/hailanbb/mediaflow/commit/5b16bd0b70088480cb227410c8dc65faf97ba8e5) | 根目录 | 有 |
| v2.5.11 | 标签 | [`315fc5d2206d`](https://github.com/hailanbb/mediaflow/commit/315fc5d2206db80012f475ddc48190535274ccf6) | 根目录 | 有 |
| v2.5.10 | 标签 | [`db280448970e`](https://github.com/hailanbb/mediaflow/commit/db280448970e51731028a00faa041e00d9ac33dd) | 根目录 | 有 |
| v2.5.9 | 标签 | [`3a8ae0b1f469`](https://github.com/hailanbb/mediaflow/commit/3a8ae0b1f469484e51ff0d4b131124161cf9637a) | 根目录 | 有 |
| v2.5.8 | 标签 | [`2a7a4a21dc85`](https://github.com/hailanbb/mediaflow/commit/2a7a4a21dc85693a109ff45045e6fab1193248a9) | 根目录 | 有 |
| v2.5.7 | 标签 | [`007f84ae6474`](https://github.com/hailanbb/mediaflow/commit/007f84ae64741859d1a97780f9541d75c2d492ec) | 根目录 | 有 |
| v2.5.6 | 标签 | [`60e701565be9`](https://github.com/hailanbb/mediaflow/commit/60e701565be9a90785d023695115fa0ac81e111e) | 根目录 | 有 |
| v2.5.5 | 标签 | [`aca9269ff754`](https://github.com/hailanbb/mediaflow/commit/aca9269ff754b45420e8ee450ff4ece6a699eb1b) | 根目录 | 有 |
| v2.5.2 | 标签 | [`2c860dd7f089`](https://github.com/hailanbb/mediaflow/commit/2c860dd7f089307815df958e0e954d7a0ac98881) | 旧版双目录 | 见子目录 |
| v2.5.1 | 标签 | [`1063e63cf843`](https://github.com/hailanbb/mediaflow/commit/1063e63cf843b9972980536897ca7c25ae80cfe7) | 旧版双目录 | 见子目录 |
