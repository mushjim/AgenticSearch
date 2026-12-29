import {
  forwardRef,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
  type KeyboardEvent,
} from 'react';
import { SendIcon, StopIcon } from './Icons';

export const MAX_QUERY_CHARS = 1000;

export interface ComposerHandle {
  focusEnd: () => void;
}

interface ComposerProps {
  multiCategory?: boolean;
  variant: 'home' | 'result';
  value: string;
  onChange: (value: string) => void;
  onSubmit: (query: string) => void;
  onStop?: () => void;
  isStreaming?: boolean;
  disabled?: boolean;
  placeholder?: string;
  hintText?: string;
}

export const Composer = forwardRef<ComposerHandle, ComposerProps>(function Composer(
  {
    variant,
    multiCategory = false,
    value,
    onChange,
    onSubmit,
    onStop,
    isStreaming = false,
    disabled = false,
    placeholder,
    hintText,
  },
  ref,
) {
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const composingRef = useRef(false);
  const [validationError, setValidationError] = useState<string | null>(null);

  const trimmed = value.trim();
  const charCount = value.length;
  const isOverLimit = charCount > MAX_QUERY_CHARS;
  const isEmpty = trimmed.length === 0;

  useImperativeHandle(ref, () => ({
    focusEnd() {
      const el = textareaRef.current;
      if (!el) {
        return;
      }
      el.focus();
      const len = el.value.length;
      el.setSelectionRange(len, len);
    },
  }));

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) {
      return;
    }
    el.style.height = 'auto';
    const lineHeight = 26;
    const minHeight = variant === 'home' ? lineHeight * 2 : lineHeight;
    const maxHeight = variant === 'home' ? lineHeight * 6 : lineHeight * 6;
    const nextHeight = Math.min(Math.max(el.scrollHeight, minHeight), maxHeight);
    el.style.height = `${nextHeight}px`;
    el.style.overflowY = el.scrollHeight > maxHeight ? 'auto' : 'hidden';
  }, [value, variant]);

  useEffect(() => {
    if (isOverLimit) {
      setValidationError(`问题超过 ${MAX_QUERY_CHARS} 字符上限（当前 ${charCount} 字符），请精简后再发送。`);
    } else if (validationError && !isEmpty) {
      setValidationError(null);
    }
  }, [charCount, isEmpty, isOverLimit, validationError]);

  const trySubmit = () => {
    if (isStreaming || disabled) {
      return;
    }
    if (isEmpty) {
      setValidationError(multiCategory ? '请输入具体问题，不能发送空白内容。' : '请输入具体的北京出行问题，不能发送空白内容。');
      return;
    }
    if (isOverLimit) {
      setValidationError(`问题超过 ${MAX_QUERY_CHARS} 字符上限（当前 ${charCount} 字符），请精简后再发送。`);
      return;
    }
    setValidationError(null);
    onSubmit(trimmed);
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter') {
      return;
    }
    if (
      composingRef.current ||
      event.nativeEvent.isComposing ||
      event.keyCode === 229
    ) {
      return;
    }
    if (event.shiftKey) {
      return;
    }
    event.preventDefault();
    if (!isStreaming) {
      trySubmit();
    }
  };

  return (
    <div className={`composer composer--${variant}`}>
      <div className={`composer-box ${isOverLimit ? 'composer-box--error' : ''}`}>
        <textarea
          ref={textareaRef}
          className="composer-textarea"
          rows={variant === 'home' ? 2 : 1}
          value={value}
          onChange={(e) => {
            onChange(e.target.value);
            if (validationError && e.target.value.trim().length > 0 && e.target.value.length <= MAX_QUERY_CHARS) {
              setValidationError(null);
            }
          }}
          onCompositionStart={() => {
            composingRef.current = true;
          }}
          onCompositionEnd={() => {
            composingRef.current = false;
          }}
          onKeyDown={handleKeyDown}
          placeholder={
            placeholder ||
            (multiCategory && (variant === 'home' ? '例如，家里没有烤箱，怎么做芝士蛋糕？' : '继续追问，或补充你的限制条件…')) ||
            (variant === 'home'
              ? '例如：带父母从和平里北街逛到雍和宫，怎么走更省力？'
              : '继续追问，例如：那坐高铁呢？或补充景点与限制条件...')
          }
          aria-label={variant === 'home' ? (multiCategory ? '输入生活攻略问题' : '输入北京出行问题') : '输入追问内容'}
          aria-invalid={isOverLimit || Boolean(validationError)}
          disabled={disabled}
        />

        <div className="composer-footer">
          <div className="composer-meta">
            <span className="composer-mode-note">
              {variant === 'home' ? '本地双路检索' : hintText || 'Enter 发送 · Shift + Enter 换行'}
            </span>
            {charCount > 800 && (
              <span className={`char-counter ${isOverLimit ? 'char-counter--over' : ''}`}>
                {charCount} / {MAX_QUERY_CHARS}
              </span>
            )}
          </div>

          <div className="composer-actions">
            {isStreaming ? (
              <button
                type="button"
                className="composer-stop-btn"
                onClick={onStop}
                aria-label="停止生成"
              >
                <StopIcon />
                <span>停止生成</span>
              </button>
            ) : (
              <button
                type="button"
                className="composer-send-btn"
                onClick={trySubmit}
                disabled={disabled || isEmpty || isOverLimit}
                aria-label="发送问题"
              >
                <SendIcon />
                <span>发送</span>
              </button>
            )}
          </div>
        </div>
      </div>

      {validationError && (
        <p className="composer-validation" role="alert">
          {validationError}
        </p>
      )}
    </div>
  );
});
