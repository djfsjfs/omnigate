import {
  defineAsyncComponent,
  defineComponent,
  getCurrentInstance,
  h,
  onMounted,
  onUnmounted,
  type AsyncComponentLoader,
  type Component,
  type ComponentPublicInstance,
} from 'vue'

export interface SafeAsyncComponentOptions {
  label?: string
  mode?: 'panel' | 'overlay'
}

const PRELOAD_RELOAD_KEY = 'omnigate_preload_reload_ts'

function createLoadingComponent(label: string, mode: 'panel' | 'overlay') {
  return defineComponent({
    name: mode === 'overlay' ? 'OgAsyncOverlayLoading' : 'OgAsyncPanelLoading',
    setup(_props, { attrs }) {
      return () => {
        if (attrs.visible === false) return null
        if (mode === 'overlay') {
          return h(
            'div',
            {
              class: 'og-backdrop fixed inset-0 z-50 flex items-center justify-center p-4',
              role: 'status',
              'aria-live': 'polite',
            },
            [
              h(
                'div',
                {
                  class: 'og-card og-modal-panel border rounded-2xl px-5 py-3.5 flex items-center gap-2.5 text-xs',
                },
                [
                  h(
                    'svg',
                    {
                      class: 'w-4 h-4 animate-spin shrink-0',
                      style: { color: 'var(--og-accent)' },
                      viewBox: '0 0 24 24',
                      fill: 'none',
                      'aria-hidden': 'true',
                    },
                    [
                      h('circle', {
                        cx: '12',
                        cy: '12',
                        r: '10',
                        stroke: 'currentColor',
                        'stroke-width': '3',
                        class: 'opacity-25',
                      }),
                      h('path', {
                        d: 'M4 12a8 8 0 0 1 8-8',
                        stroke: 'currentColor',
                        'stroke-width': '3',
                        'stroke-linecap': 'round',
                        class: 'opacity-90',
                      }),
                    ]
                  ),
                  h('span', { class: 'font-medium' }, `正在加载 ${label}...`),
                ]
              ),
            ]
          )
        }

        return h(
          'div',
          {
            class: 'og-card border rounded-xl p-5 space-y-3',
            role: 'status',
            'aria-live': 'polite',
            'aria-label': `正在加载 ${label}`,
          },
          [
            h('div', { class: 'og-skeleton h-4 w-44 rounded' }),
            h('div', { class: 'og-skeleton h-3 w-full rounded' }),
            h('div', { class: 'og-skeleton h-3 w-3/4 rounded' }),
          ]
        )
      }
    },
  })
}

function createErrorComponent(label: string, mode: 'panel' | 'overlay') {
  return defineComponent({
    name: mode === 'overlay' ? 'OgAsyncOverlayError' : 'OgAsyncPanelError',
    props: {
      error: {
        type: null,
        default: null,
      },
    },
    emits: ['close'],
    setup(props, { emit }) {
      const inst = getCurrentInstance()

      const closeOverlay = () => {
        emit('close')
        inst?.parent?.emit('close')
      }

      const retryLoad = () => {
        window.location.reload()
      }

      const refreshLatest = () => {
        try {
          sessionStorage.removeItem(PRELOAD_RELOAD_KEY)
        } catch {
          // ignore storage errors
        }
        window.location.reload()
      }

      const onKeydown = (e: KeyboardEvent) => {
        if (mode === 'overlay' && e.key === 'Escape') {
          e.preventDefault()
          e.stopPropagation()
          closeOverlay()
        }
      }

      onMounted(() => {
        if (mode === 'overlay') {
          window.addEventListener('keydown', onKeydown, true)
        }
      })

      onUnmounted(() => {
        if (mode === 'overlay') {
          window.removeEventListener('keydown', onKeydown, true)
        }
      })

      return () => {
        if (inst?.parent?.vnode.props?.visible === false) return null

        const errMsg =
          props.error instanceof Error
            ? props.error.message
            : typeof props.error === 'string'
              ? props.error
              : ''

        const bodyCard = h(
          'div',
          {
            class:
              mode === 'overlay'
                ? 'og-card og-modal-panel border rounded-2xl max-w-md w-full p-5 space-y-3.5 text-xs'
                : 'og-card border rounded-xl p-5 max-w-lg mx-auto my-4 space-y-3.5 text-xs',
          },
          [
            h('div', { class: 'flex items-start justify-between gap-3' }, [
              h('div', { class: 'flex items-start gap-2.5 min-w-0' }, [
                h(
                  'div',
                  {
                    class: 'og-badge-warn w-8 h-8 rounded-xl flex items-center justify-center shrink-0',
                    'aria-hidden': 'true',
                  },
                  [
                    h(
                      'svg',
                      {
                        class: 'w-4 h-4',
                        viewBox: '0 0 24 24',
                        fill: 'none',
                        stroke: 'currentColor',
                        'stroke-width': '2',
                      },
                      [
                        h('path', {
                          d: 'M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z',
                        }),
                        h('line', { x1: '12', y1: '9', x2: '12', y2: '13' }),
                        h('line', { x1: '12', y1: '17', x2: '12.01', y2: '17' }),
                      ]
                    ),
                  ]
                ),
                h('div', { class: 'space-y-1 min-w-0' }, [
                  h('div', { class: 'font-semibold text-sm' }, `${label} 加载失败`),
                  h(
                    'p',
                    { class: 'og-muted leading-relaxed' },
                    `${label} 加载失败，可能由于系统刚发布新版本或网络暂时波动。`
                  ),
                  errMsg
                    ? h(
                        'p',
                        {
                          class: 'og-surface border rounded-lg px-2.5 py-1.5 font-mono text-[10px] og-muted break-all',
                        },
                        errMsg
                      )
                    : null,
                ]),
              ]),
              mode === 'overlay'
                ? h(
                    'button',
                    {
                      type: 'button',
                      class: 'og-icon-btn shrink-0',
                      'aria-label': `关闭 ${label}`,
                      onClick: closeOverlay,
                    },
                    '✕'
                  )
                : null,
            ]),
            h('div', { class: 'flex flex-wrap items-center justify-end gap-2 pt-1' }, [
              mode === 'overlay'
                ? h(
                    'button',
                    {
                      type: 'button',
                      class: 'og-btn-ghost border px-3 py-1.5 rounded-lg cursor-pointer mr-auto',
                      onClick: closeOverlay,
                    },
                    '关闭 (Esc)'
                  )
                : null,
              h(
                'button',
                {
                  type: 'button',
                  class: 'og-btn-ghost border px-3 py-1.5 rounded-lg cursor-pointer',
                  onClick: retryLoad,
                },
                '重试加载'
              ),
              h(
                'button',
                {
                  type: 'button',
                  class: 'og-btn-primary px-3.5 py-1.5 rounded-lg font-medium cursor-pointer',
                  onClick: refreshLatest,
                },
                '刷新获取最新版'
              ),
            ]),
          ]
        )

        if (mode === 'overlay') {
          return h(
            'div',
            {
              class: 'og-backdrop fixed inset-0 z-50 flex items-center justify-center p-4',
              role: 'alertdialog',
              'aria-modal': 'true',
              onClick: (e: MouseEvent) => {
                if (e.target === e.currentTarget) closeOverlay()
              },
            },
            [bodyCard]
          )
        }

        return bodyCard
      }
    },
  })
}

export function defineSafeAsyncComponent<
  T extends Component = { new (): ComponentPublicInstance },
>(loader: AsyncComponentLoader<T>, options?: SafeAsyncComponentOptions): T {
  const mode = options?.mode ?? 'panel'
  const label = options?.label?.trim() || '模块'

  return defineAsyncComponent<T>({
    loader,
    delay: mode === 'panel' ? 120 : 150,
    timeout: 15000,
    loadingComponent: createLoadingComponent(label, mode),
    errorComponent: createErrorComponent(label, mode),
    onError(_err, retry, fail, attempts) {
      if (attempts <= 1) {
        setTimeout(retry, 400)
      } else {
        fail()
      }
    },
  })
}
