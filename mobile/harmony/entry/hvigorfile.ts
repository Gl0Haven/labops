import { hapTasks } from '@ohos/hvigor-ohos-plugin';
import type { HvigorNode } from '@ohos/hvigor';
import { copyFileSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

// SDK 26 downsamples launcher layers to 512 px. Keep the 1024 px originals
// in the release HAP, after resource IDs are assigned and before signing.
const launcherLayers = {
  pluginId: 'labops-launcher-layers',
  apply(node: HvigorNode) {
    node.registerTask({
      name: 'preserveLauncherLayers',
      dependencies: ['default@CompileResource'],
      postDependencies: ['default@ProcessCompiledResources'],
      run() {
        const entry = node.getNodePath();
        const media = 'resources/base/media';
        for (const name of ['labops_background.png', 'labops_foreground.png']) {
          const original = join(entry, '../AppScope', media, name);
          const compiled = join(entry, 'build/default/intermediates/res/default', media, name);
          if (!readFileSync(compiled).equals(readFileSync(original))) {
            copyFileSync(original, compiled);
          }
        }
      }
    });
  }
};

export default {
  system: hapTasks,
  plugins: [launcherLayers]
};
