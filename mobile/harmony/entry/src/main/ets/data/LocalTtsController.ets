import { textToSpeech } from '@kit.CoreSpeechKit';

export interface LocalTtsListener {
  onFinished: () => void;
  onError: (message: string) => void;
}

/**
 * An offline, user-triggered speech controller. It never requests microphone
 * access and does not enable background playback. The engine is created lazily
 * only after the user presses a reply's "朗读" button.
 */
export class LocalTtsController {
  private engine: textToSpeech.TextToSpeechEngine | undefined;
  private activeRequestId: string = '';
  private listener: LocalTtsListener | undefined;
  private requestSequence: number = 0;

  public async speak(textInput: string, listener: LocalTtsListener): Promise<void> {
    const text: string = textInput.trim();
    if (text.length === 0 || text.length > 10000) {
      throw new Error('回复内容为空或过长，无法朗读');
    }
    this.stop();
    const sequence: number = this.requestSequence;
    if (this.engine === undefined) {
      try {
        const created = await textToSpeech.createEngine({
          language: 'zh-CN',
          person: 13,
          online: 1,
          extraParams: { isBackStage: false }
        });
        if (sequence !== this.requestSequence) {
          created.shutdown();
          return;
        }
        this.engine = created;
      } catch (error) {
        if (sequence !== this.requestSequence) {
          return;
        }
        throw new Error('本机离线朗读引擎不可用');
      }
    }
    this.listener = listener;
    this.activeRequestId = 'labopstts' + String(this.requestSequence) + String(Date.now());
    const requestId: string = this.activeRequestId;
    const engine: textToSpeech.TextToSpeechEngine = this.engine;
    const speakListener: textToSpeech.SpeakListener = {
      onStart: (_id: string, _response: textToSpeech.StartResponse): void => {},
      onComplete: (id: string, _response: textToSpeech.CompleteResponse): void => this.finish(id),
      onStop: (id: string, _response: textToSpeech.StopResponse): void => this.finish(id),
      onError: (id: string, _errorCode: number, errorMessage: string): void => this.fail(id, errorMessage)
    };
    engine.setListener(speakListener);
    try {
      engine.speak(text, { requestId: requestId, extraParams: { isBackStage: false } });
    } catch (error) {
      this.activeRequestId = '';
      this.listener = undefined;
      throw new Error('本机离线朗读引擎不可用');
    }
  }

  public stop(): void {
    this.requestSequence += 1;
    const engine: textToSpeech.TextToSpeechEngine | undefined = this.engine;
    if (engine !== undefined && this.activeRequestId.length > 0) {
      try {
        engine.stop();
      } catch (error) {
        // The UI state is still cleared below; a later release closes the engine.
      }
    }
    this.activeRequestId = '';
    const listener: LocalTtsListener | undefined = this.listener;
    this.listener = undefined;
    if (listener !== undefined) {
      listener.onFinished();
    }
  }

  public release(): void {
    this.stop();
    const engine: textToSpeech.TextToSpeechEngine | undefined = this.engine;
    this.engine = undefined;
    if (engine !== undefined) {
      try {
        engine.shutdown();
      } catch (error) {
        // Release is best effort; no speech state or user text is retained.
      }
    }
  }

  private finish(requestId: string): void {
    if (requestId !== this.activeRequestId) {
      return;
    }
    this.activeRequestId = '';
    const listener: LocalTtsListener | undefined = this.listener;
    this.listener = undefined;
    if (listener !== undefined) {
      listener.onFinished();
    }
  }

  private fail(requestId: string, message: string): void {
    if (requestId !== this.activeRequestId) {
      return;
    }
    this.activeRequestId = '';
    const listener: LocalTtsListener | undefined = this.listener;
    this.listener = undefined;
    if (listener !== undefined) {
      listener.onError(message.length > 0 ? message : '本机离线朗读失败');
      listener.onFinished();
    }
  }
}
