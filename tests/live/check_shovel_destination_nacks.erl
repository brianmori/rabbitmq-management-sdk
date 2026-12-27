%% The disposable vhost has one shovel and no other publishers to its destination.
Name = {list_to_binary(Vhost), <<"transfer">>},
{Name, Sup, _, _} = lists:keyfind(Name, 1, mirrored_supervisor:which_children(rabbit_shovel_dyn_worker_sup_sup)),
{Name, Worker, _, _} = lists:keyfind(Name, 1, supervisor2:which_children(Sup)),
User = os:getenv("RABBITMQ_DEFAULT_USER"),
Password = os:getenv("RABBITMQ_DEFAULT_PASS"),
{ok, Params} = amqp_uri:parse("amqp://" ++ User ++ ":" ++ Password ++ "@/" ++ Vhost),
{ok, Connection} = amqp_connection:start(Params),
try
    {ok, Channel} = amqp_connection:open_channel(Connection),
    {'confirm.select_ok'} = amqp_channel:call(Channel, {'confirm.select', false}),
    ok = amqp_channel:register_confirm_handler(Channel, self()),
    Session = trace:session_create(sdk_shovel_nacks, self(), []),
    try
        %% Trace only negative publisher confirms received by this worker.
        1 = trace:recv(Session, [{['_', '_', {'basic.nack', '_', '_', '_'}], [], []}], []),
        1 = trace:process(Session, Worker, true, ['receive']),
        Properties = rabbit_framing_amqp_0_9_1:decode_properties(60, <<0:16>>),
        amqp_channel:cast(Channel, {'basic.publish', 0, <<>>, <<"source">>, true, false},
                          {amqp_msg, Properties, <<"blocked-forward">>}),
        receive
            {'basic.ack', _, _} -> ok
        after 5000 -> error(source_publish_not_confirmed)
        end,
        %% Wait for terminal settlement without consuming the message checked by pytest.
        Deadline = erlang:monotonic_time(millisecond) + 8000,
        Passive = {'queue.declare', 0, <<"parking">>, true, false, false, false, false, []},
        WaitForParking = fun Wait() ->
            case amqp_channel:call(Channel, Passive) of
                {'queue.declare_ok', <<"parking">>, 1, _} -> ok;
                {'queue.declare_ok', <<"parking">>, 0, _} ->
                    case erlang:monotonic_time(millisecond) < Deadline of
                        true -> timer:sleep(25), Wait();
                        false -> error(message_not_parked)
                    end
            end
        end,
        ok = WaitForParking(),
        %% Drain through the trace barrier, including any unexpected retries.
        Ref = trace:delivered(Session, Worker),
        CountNacks = fun Count(Seen) ->
            receive
                {trace, Worker, 'receive', {'basic.nack', _, _, _}} -> Count(Seen + 1);
                {trace_delivered, Worker, Ref} -> Seen
            after 2000 -> error(trace_not_delivered)
            end
        end,
        {destination_nacks, CountNacks(0)}
    after
        trace:session_destroy(Session)
    end
after
    amqp_connection:close(Connection)
end.
