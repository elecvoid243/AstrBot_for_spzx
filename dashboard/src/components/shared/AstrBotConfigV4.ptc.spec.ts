import { mount } from '@vue/test-utils'
import { nextTick, reactive } from 'vue'
import { expect, it } from 'vitest'
import { createVuetify } from 'vuetify'
import * as components from 'vuetify/components'
import translations from '@/i18n/locales/zh-CN/features/config-metadata.json'
import AstrBotConfigV4 from './AstrBotConfigV4.vue'

it('disables only the conflicting local runner choice and preserves profile values', async () => {
  const misc = reactive({ tool_schema_mode: 'full', ptc_enabled: false })
  const text = translations.ai_group.others.agent_runner.config.misc
  const items = {
    'agent_runner.config.misc.tool_schema_mode': {
      ...text.tool_schema_mode,
      type: 'string',
      options: ['skills_like', 'full', 'tool_discovery'],
    },
    'agent_runner.config.misc.ptc_enabled': { ...text.ptc_enabled, type: 'bool' },
  }
  const wrapper = mount(AstrBotConfigV4, {
    props: {
      metadata: { others: { type: 'object', items } },
      metadataKey: 'others',
      iterable: { agent_runner: { runner_type: 'local', config: { misc } } },
    },
    global: { plugins: [createVuetify({ components })] },
  })
  const select = wrapper.getComponent(components.VSelect)
  const toggle = wrapper.getComponent(components.VSwitch)
  expect(wrapper.text()).toContain(text.tool_schema_mode.hint)
  expect(wrapper.text()).toContain(text.ptc_enabled.hint)
  toggle.vm.$emit('update:modelValue', true)
  await nextTick()
  expect(misc).toEqual({ tool_schema_mode: 'full', ptc_enabled: true })
  expect(select.props('items')).toMatchObject([
    { value: 'skills_like', props: { disabled: true } },
    { value: 'full', props: { disabled: false } },
    { value: 'tool_discovery', props: { disabled: false } },
  ])
  select.vm.$emit('update:modelValue', 'tool_discovery')
  await nextTick()
  expect(misc.ptc_enabled).toBe(true)
  toggle.vm.$emit('update:modelValue', false)
  await nextTick()
  expect(misc.tool_schema_mode).toBe('tool_discovery')
  select.vm.$emit('update:modelValue', 'skills_like')
  await nextTick()
  expect(toggle.props('disabled')).toBe(true)
  expect(misc).toEqual({ tool_schema_mode: 'skills_like', ptc_enabled: false })
  select.vm.$emit('update:modelValue', 'full')
  await nextTick()
  expect(toggle.props('disabled')).toBe(false)
  wrapper.unmount()
})
